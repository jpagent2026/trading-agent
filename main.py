
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from alpaca.trading.client import TradingClient
from alpaca.trading.requests import (
    MarketOrderRequest,
    GetOrdersRequest,
    StopOrderRequest,
    StopLossRequest,
    TakeProfitRequest,
)
from alpaca.trading.enums import OrderSide, TimeInForce, QueryOrderStatus, OrderClass
from datetime import datetime, timedelta, time as dtime
import os
import threading
import time as time_module
import pytz
import sqlite3
from pathlib import Path
import httpx
import json
import math

app = FastAPI()

# === RISK SETTINGS (env-overridable) ===
MAX_POSITIONS = int(os.getenv("MAX_POSITIONS", "8"))
MAX_TRADES_PER_DAY = int(os.getenv("MAX_TRADES_PER_DAY", "3"))
DAILY_LOSS_LIMIT_PCT = float(os.getenv("DAILY_LOSS_LIMIT_PCT", "3.0"))
RISK_PCT = float(os.getenv("RISK_PCT", "0.01"))
MAX_POSITION_PCT = float(os.getenv("MAX_POSITION_PCT", "0.25"))
MIN_STOP_PCT = float(os.getenv("MIN_STOP_PCT", "0.015"))
SHORTS_ENABLED = os.getenv("SHORTS_ENABLED", "false").lower() in ("true", "1", "yes")
SHORT_RISK_PCT = float(os.getenv("SHORT_RISK_PCT", "0.005"))

# === PHASE 2 STEP 1: watchlist gate (display only for /status) ===
DEFAULT_WATCHLIST = ("AAPL", "MSFT", "NVDA")

# === PHASE 2 STEP 2: signal log ===
SIGNAL_LOG = []
SIGNAL_LOG_MAX = 200

# === PHASE 2 STEP 4: market regime filter ===
# A RISK-OFF reading (risk_on == "no") sets veto=True, and /approve then refuses NEW LONG BUYS.
# Sells, covers, and broker stop/target exits are never blocked. If the reading cannot be
# computed (regime "unknown"), veto stays False and buys are allowed (fail-open), with a log line.
REGIME_CACHE = {"at": None, "note": None}
REGIME_TTL_SECONDS = 1800

# === PHASE 2 STEP 5: industry map (log only, never vetoes) ===
INDUSTRY_FEED = "https://heartbeat-backtest-production.up.railway.app/industry_ranking.json"
STOCK_INDUSTRY = {
    "NVDA": "SMH",
    "MSFT": "IGV",
}
INDUSTRY_CACHE = {"at": None, "payload": None}
INDUSTRY_TTL_SECONDS = 6 * 3600

# === Persistent decision log ===
DB_PATH = Path("/data/agent200.db")
DB_PATH.parent.mkdir(parents=True, exist_ok=True)

def init_db():
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS signals (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                time TEXT,
                ticker TEXT,
                action TEXT,
                result TEXT,
                reason TEXT,
                regime TEXT,
                risk_on TEXT,
                industry_etf TEXT,
                industry_tier TEXT,
                would_skip INTEGER,
                raw_json TEXT
            )
        """)
        conn.commit()

def persist_signal(row: dict):
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("""
            INSERT INTO signals (
                time, ticker, action, result, reason,
                regime, risk_on, industry_etf, industry_tier, would_skip, raw_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            row.get("time"),
            row.get("ticker"),
            row.get("action"),
            row.get("result"),
            row.get("reason"),
            row.get("regime"),
            row.get("risk_on"),
            row.get("industry_etf"),
            row.get("industry_tier"),
            1 if row.get("would_skip") else 0,
            str(row),
        ))
        conn.commit()

def get_recent_signals(limit: int = 50):
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT * FROM signals ORDER BY id DESC LIMIT ?",
            (limit,)
        ).fetchall()
        return [dict(r) for r in rows]

def get_latest_signal_for(ticker: str):
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT * FROM signals WHERE ticker = ? ORDER BY id DESC LIMIT 1",
            (ticker.upper(),)
        ).fetchone()
        return dict(row) if row else None

def end_of_day_summary():
    today = datetime.now(ET).strftime("%Y-%m-%d")
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT * FROM signals WHERE time LIKE ? ORDER BY id",
            (f"{today}%",)
        ).fetchall()
    signals = [dict(r) for r in rows]
    allowed = [s for s in signals if s["result"] == "allowed"]
    blocked = [s for s in signals if s["result"] == "blocked"]
    return {
        "date": today,
        "total_signals": len(signals),
        "allowed": len(allowed),
        "blocked": len(blocked),
        "signals": signals[-30:],
    }

async def generate_memo(ticker: str, signal_row: dict) -> dict:
    api_key = os.getenv("ANTHROPIC_API_KEY")
    if not api_key:
        return {
            "ticker": ticker,
            "thesis": "No ANTHROPIC_API_KEY set",
            "risks": "—",
            "confidence": 0.0,
            "note": "second opinion only — no order impact",
            "based_on_signal": signal_row.get("time"),
        }
    prompt = (
        f"Second-opinion memo only. Do not recommend size or orders.\n"
        f"Ticker: {ticker}\n"
        f"Last signal: {signal_row.get('action')} {signal_row.get('result')} — {signal_row.get('reason')}\n"
        f"Regime: {signal_row.get('regime')} risk_on={signal_row.get('risk_on')}\n"
        f"Industry: {signal_row.get('industry_etf')} tier={signal_row.get('industry_tier')}\n"
        f"Return only valid JSON with keys: thesis, risks, confidence (0.0-1.0), note.\n"
        f"Example: {{\"thesis\": \"one sentence\", \"risks\": \"one sentence\", \"confidence\": 0.6, \"note\": \"second opinion only\"}}"
    )
    try:
        async with httpx.AsyncClient() as client:
            resp = await client.post(
                "https://api.anthropic.com/v1/messages",
                headers={
                    "x-api-key": api_key,
                    "anthropic-version": "2023-06-01",
                    "content-type": "application/json",
                },
                json={
                    "model": "claude-haiku-4-5-20251001",
                    "max_tokens": 300,
                    "messages": [{"role": "user", "content": prompt}],
                },
                timeout=30,
            )
            resp.raise_for_status()
            text = resp.json()["content"][0]["text"]
            start = text.find("{")
            end = text.rfind("}") + 1
            parsed = json.loads(text[start:end]) if start >= 0 else {}
            return {
                "ticker": ticker,
                "thesis": parsed.get("thesis", ""),
                "risks": parsed.get("risks", ""),
                "confidence": float(parsed.get("confidence", 0.0)),
                "note": parsed.get("note", "second opinion only"),
                "based_on_signal": signal_row.get("time"),
            }
    except Exception as e:
        return {
            "ticker": ticker,
            "thesis": "memo failed",
            "risks": str(e),
            "confidence": 0.0,
            "note": "second opinion only — no order impact",
            "based_on_signal": signal_row.get("time"),
        }

def load_watchlist():
    raw = os.getenv("WATCHLIST", "")
    parts = [p.strip().upper() for p in raw.replace(";", ",").split(",") if p.strip()]
    return set(parts) if parts else set(DEFAULT_WATCHLIST)

WATCHLIST = load_watchlist()

def normalize_ticker(ticker):
    """Keep class shares intact. BRK.B stays BRK.B; BF-B becomes BF.B."""
    t = (ticker or "").strip().upper()
    if ":" in t:
        t = t.split(":")[-1]
    # Convert common class-share dash form to dot form
    if "-" in t and len(t.split("-")[-1]) == 1:
        t = t.replace("-", ".")
    return t

def on_watchlist(ticker):
    return ticker in WATCHLIST

ET = pytz.timezone("America/New_York")

# === Deployed version (read-only, shown on /status) ===
# Railway sets RAILWAY_GIT_COMMIT_SHA (and RAILWAY_DEPLOYMENT_ID) automatically on GitHub-triggered
# deploys, so no env var needs to be added. Anywhere else this reads "unknown".
PROCESS_STARTED_AT = datetime.now(pytz.utc)

def deployed_version():
    sha = (os.getenv("RAILWAY_GIT_COMMIT_SHA") or "").strip()
    return {
        "commit": sha or "unknown",
        "commit_short": sha[:7] if sha else "unknown",
        "deployment_id": (os.getenv("RAILWAY_DEPLOYMENT_ID") or "").strip() or "unknown",
        "started_at": PROCESS_STARTED_AT.astimezone(ET).isoformat(timespec="seconds"),
    }

def now_et():
    return datetime.now(ET).strftime("%Y-%m-%d %H:%M:%S ET")

def classify_regime(closes):
    if len(closes) < 21:
        return {"regime": "unknown", "risk_on": "unknown", "basis": "QQQ", "note": "not enough bars"}
    last = closes[-1]
    sma20 = sum(closes[-20:]) / 20
    prior_sma20 = sum(closes[-21:-1]) / 20
    week_ago = closes[-6]
    five_day = (last - week_ago) / week_ago * 100 if week_ago else 0
    window = closes[-10:]
    span = (max(window) - min(window)) / last * 100 if last else 0
    if span >= 6:
        regime = "volatile"
    elif last > sma20 and sma20 >= prior_sma20 and five_day > 0:
        regime = "trend_up"
    elif last < sma20 and sma20 <= prior_sma20 and five_day < 0:
        regime = "trend_down"
    else:
        regime = "chop"
    risk_on = "yes" if regime == "trend_up" else "no"
    return {
        "regime": regime,
        "risk_on": risk_on,
        "basis": "QQQ",
        "last": round(last, 2),
        "sma20": round(sma20, 2),
        "five_day_pct": round(five_day, 2),
        "ten_day_span_pct": round(span, 2),
        # Veto = the filter's own RISK-OFF reading (anything other than trend_up). No new thresholds.
        "veto": risk_on == "no",
    }

def shadow_regime():
    cached = REGIME_CACHE.get("note")
    cached_at = REGIME_CACHE.get("at")
    if cached and cached_at and (datetime.now(ET) - cached_at).total_seconds() < REGIME_TTL_SECONDS:
        return cached
    try:
        from alpaca.data.historical import StockHistoricalDataClient
        from alpaca.data.requests import StockBarsRequest
        from alpaca.data.timeframe import TimeFrame
        data_client = StockHistoricalDataClient(
            get_alpaca_key(),
            get_alpaca_secret(),
        )
        end = datetime.now(ET)
        start = end - timedelta(days=50)
        request = StockBarsRequest(
            symbol_or_symbols="QQQ",
            timeframe=TimeFrame.Day,
            start=start,
            end=end,
        )
        bars = data_client.get_stock_bars(request)
        closes = [float(b.close) for b in bars["QQQ"]]
        note = classify_regime(closes)
        REGIME_CACHE["note"] = note
        REGIME_CACHE["at"] = datetime.now(ET)
        return note
    except Exception as e:
        return {"regime": "unknown", "risk_on": "unknown", "note": str(e), "veto": False}

def qqq_above_sma50() -> bool:
    """True if QQQ is above its 50-day SMA. Used only to block shorts."""
    try:
        from alpaca.data.historical import StockHistoricalDataClient
        from alpaca.data.requests import StockBarsRequest
        from alpaca.data.timeframe import TimeFrame
        data_client = StockHistoricalDataClient(get_alpaca_key(), get_alpaca_secret())
        end = datetime.now(ET)
        start = end - timedelta(days=80)
        request = StockBarsRequest(
            symbol_or_symbols="QQQ",
            timeframe=TimeFrame.Day,
            start=start,
            end=end,
        )
        bars = data_client.get_stock_bars(request)
        closes = [float(b.close) for b in bars["QQQ"]]
        if len(closes) < 50:
            return False
        sma50 = sum(closes[-50:]) / 50
        return closes[-1] > sma50
    except Exception:
        return False

def industry_note(ticker):
    etf = STOCK_INDUSTRY.get(ticker, "neutral")
    return {"etf": etf, "tier": "neutral", "would_skip": False}

def log_signal(action, ticker, result, reason, extra=None):
    regime = shadow_regime()
    ind = industry_note(ticker)
    row = {
        "time": now_et(),
        "ticker": ticker,
        "action": action,
        "result": result,
        "reason": reason,
        "regime": regime.get("regime"),
        "risk_on": regime.get("risk_on"),
        "industry_etf": ind.get("etf"),
        "industry_tier": ind.get("tier"),
        "would_skip": ind.get("would_skip", False),
    }
    if extra:
        row.update(extra)
    SIGNAL_LOG.append(row)
    if len(SIGNAL_LOG) > SIGNAL_LOG_MAX:
        SIGNAL_LOG.pop(0)
    print(
        f"SIGNAL time={row['time']} ticker={ticker} action={action} result={result} "
        f"reason={reason} regime={row['regime']} risk_on={row['risk_on']} "
        f"industry={row['industry_etf']} tier={row['industry_tier']} "
        f"would_skip={str(row['would_skip']).lower()}"
    )
    try:
        persist_signal(row)
    except Exception as e:
        print(f"LOG_ERROR persist_signal failed: {e}")
        row["log_error"] = True
    return row

def get_alpaca_key():
    return os.getenv("ALPACA_API_KEY") or os.getenv("ALPACA_PAPER_KEY_ID")

def get_alpaca_secret():
    return os.getenv("ALPACA_SECRET_KEY") or os.getenv("ALPACA_PAPER_SECRET_KEY")

def get_trading_client():
    return TradingClient(get_alpaca_key(), get_alpaca_secret(), paper=True)

def is_hedge_symbol(symbol):
    """True only for HEDGE_TICKER (default SH). See hedge.py; never raises."""
    try:
        import hedge as _hedge
        return _hedge.is_hedge_ticker(symbol)
    except Exception:
        return False

def hedge_sizing_equity(equity):
    """Equity a non-hedge buy may size against: max(0, equity - hedge target value)."""
    try:
        import hedge as _hedge
        return _hedge.sizing_equity(equity)
    except Exception:
        return float(equity)

def is_market_open(client=None):
    """Holiday-aware. Uses Alpaca clock."""
    try:
        c = client or get_trading_client()
        clock = c.get_clock()
        return bool(clock.is_open)
    except Exception:
        # Fallback to simple hours if clock fails
        now = datetime.now(ET)
        if now.weekday() >= 5:
            return False
        market_open = now.replace(hour=9, minute=30, second=0, microsecond=0)
        market_close = now.replace(hour=16, minute=0, second=0, microsecond=0)
        return market_open <= now <= market_close

def get_today_start():
    return datetime.now(ET).replace(hour=0, minute=0, second=0, microsecond=0)

def get_open_positions_count(client):
    return len(client.get_all_positions())

def get_position_qty(client, ticker):
    try:
        position = client.get_open_position(ticker)
        qty = float(position.qty)
        return qty
    except Exception:
        return 0.0

def check_daily_loss_limit(client):
    account = client.get_account()
    equity = float(account.equity)
    last_equity = float(account.last_equity)
    if last_equity <= 0:
        return True, 0.0
    change_pct = ((equity - last_equity) / last_equity) * 100
    if change_pct <= -DAILY_LOSS_LIMIT_PCT:
        return False, change_pct
    return True, change_pct

def get_today_orders(client):
    request = GetOrdersRequest(
        status=QueryOrderStatus.ALL,
        after=get_today_start()
    )
    return client.get_orders(request)

def order_status_str(order):
    return str(getattr(order.status, "value", order.status)).lower()

def order_side_str(order):
    return str(getattr(order.side, "value", order.side)).lower()

def count_entry_trades_today(client):
    """Count only buys and shorts (entries). Sells and covers do not count."""
    count = 0
    for o in get_today_orders(client):
        if order_status_str(o) == "filled" and order_side_str(o) == "buy":
            # Heuristic: buy that opened or added is an entry. We count all filled buys
            # as entries for simplicity; covers of shorts are also buys but rare.
            # For strictness we count filled buys and filled sells that opened shorts.
            count += 1
        elif order_status_str(o) == "filled" and order_side_str(o) == "sell":
            # A filled sell could be an exit or a short entry. We treat short entries
            # as counted via the action we log; for order counting we only count buys
            # as entries here. Shorts are counted separately when submitted.
            pass
    return count

def ticker_side_today(client, ticker, side):
    for o in get_today_orders(client):
        symbol = str(getattr(o, "symbol", "")).upper()
        if (
            symbol == ticker.upper()
            and order_side_str(o) == side
            and order_status_str(o) in [
                "filled", "partially_filled", "new", "accepted", "pending_new"
            ]
        ):
            return True
    return False

def sold_ticker_today(client, ticker):
    return ticker_side_today(client, ticker, "sell")

def bought_ticker_today(client, ticker):
    return ticker_side_today(client, ticker, "buy")

def order_type_str(order):
    return str(getattr(getattr(order, "order_type", ""), "value", getattr(order, "order_type", ""))).lower()

def is_stop_order(order):
    return "stop" in order_type_str(order)

# Statuses in which a resting stop (e.g. the stop leg of an OTO entry) is still live.
LIVE_STOP_STATUSES = ("new", "held", "accepted", "pending_new", "partially_filled")

def has_pending_order(client, ticker):
    for o in get_today_orders(client):
        symbol = str(getattr(o, "symbol", "")).upper()
        if symbol != ticker.upper():
            continue
        status = order_status_str(o)
        # A resting protective stop leg is not a "pending order"; exits cancel it first.
        if is_stop_order(o) and status in ("new", "held"):
            continue
        if status in ["new", "accepted", "pending_new", "partially_filled"]:
            return True
    return False

def _flatten_orders(orders):
    """Yield each order and, recursively, any nested legs."""
    for o in orders or []:
        yield o
        legs = getattr(o, "legs", None) or []
        if legs:
            yield from _flatten_orders(legs)

def cancel_open_stops(client, ticker: str):
    """Cancel live stop orders for a ticker (including held OTO/bracket stop legs) before exiting."""
    queries = [
        # Currently open orders (any age, e.g. GTC stops from earlier days), legs listed flat.
        GetOrdersRequest(status=QueryOrderStatus.OPEN, symbols=[ticker]),
        # Same, rolled up under parents, so held child legs are visible via .legs.
        GetOrdersRequest(status=QueryOrderStatus.OPEN, symbols=[ticker], nested=True),
        # All of today's orders, filtered locally, in case held legs are omitted from the open query.
        GetOrdersRequest(status=QueryOrderStatus.ALL, symbols=[ticker], after=get_today_start(), nested=True),
    ]
    seen = set()
    cancelled = []
    for req in queries:
        try:
            orders = client.get_orders(req)
        except Exception:
            continue
        for o in _flatten_orders(orders):
            oid = str(getattr(o, "id", ""))
            if not oid or oid in seen:
                continue
            symbol = str(getattr(o, "symbol", ticker) or ticker).upper()
            if symbol != ticker.upper():
                continue
            if not is_stop_order(o) or order_status_str(o) not in LIVE_STOP_STATUSES:
                continue
            seen.add(oid)
            try:
                client.cancel_order_by_id(o.id)
                cancelled.append(o)
            except Exception:
                pass
    return cancelled

def is_shortable(client, ticker: str) -> bool:
    try:
        asset = client.get_asset(ticker)
        return bool(getattr(asset, "shortable", False) and getattr(asset, "easy_to_borrow", False))
    except Exception:
        return False

def parse_optional_sell_qty(raw):
    """Optional qty on a /approve SELL. (None, None) if omitted, meaning sell the full long.
    Otherwise (qty, None) for a whole number of shares >= 1, or (None, (reason, message))."""
    if raw is None or (isinstance(raw, str) and not str(raw).strip()):
        return None, None
    if isinstance(raw, bool):
        return None, ("bad_qty", "qty must be a number of shares")
    try:
        qty = float(raw)
    except Exception:
        return None, ("bad_qty", "qty must be a number of shares")
    if not math.isfinite(qty) or qty != int(qty) or qty < 1:
        return None, ("bad_qty", "qty must be a whole number of shares of at least 1")
    return int(qty), None


def parse_stop_value(stop_raw):
    """Return (stop, None) for a usable positive number, else (None, (reason, message))."""
    if stop_raw is None or (isinstance(stop_raw, str) and not stop_raw.strip()):
        return None, ("stop_required", "a buy must include a stop price; buys without a stop are rejected")
    if isinstance(stop_raw, bool):
        return None, ("bad_stop", "stop must be a number")
    try:
        stop = float(stop_raw)
    except Exception:
        return None, ("bad_stop", "stop must be a number")
    if not math.isfinite(stop):
        return None, ("bad_stop", "stop must be a finite number")
    if stop <= 0:
        return None, ("bad_stop", "stop must be greater than 0")
    return stop, None

def bad_stop_rejection(action: str, ticker: str, stop_raw, reason: str, message: str, entry=None):
    """422 response for a buy whose stop is missing or invalid. Logged like every other block."""
    log_signal(action, ticker, "blocked", f"approve: {reason} ({message})")
    content = {
        "status": "rejected",
        "reason": reason,
        "action": action,
        "ticker": ticker,
        "stop_received": stop_raw if isinstance(stop_raw, (int, float, str, type(None))) else str(stop_raw),
        "message": f"Buy rejected: {message}.",
    }
    if entry is not None:
        content["entry_price"] = entry
    return JSONResponse(status_code=422, content=content)

def compute_qty(equity: float, entry: float, stop: float, risk_pct: float) -> int:
    """Risk-based quantity. Returns 0 if invalid."""
    if entry <= 0 or stop <= 0:
        return 0
    risk_per_share = abs(entry - stop)
    if risk_per_share <= 0:
        return 0
    dollar_risk = equity * risk_pct
    raw = math.floor(dollar_risk / risk_per_share)
    max_shares = math.floor((equity * MAX_POSITION_PCT) / entry)
    qty = max(0, min(raw, max_shares))
    return int(qty)

def regime_veto_refusal(action: str, ticker: str, reading: dict):
    """409 response for a buy refused by the regime filter. Logged like every other block."""
    regime_name = reading.get("regime")
    message = (
        f"Buy refused: the market regime filter reads RISK-OFF "
        f"(QQQ regime '{regime_name}', risk_on='{reading.get('risk_on')}'), "
        f"so new long buys are blocked. Sells, covers, and stop/target exits are not affected."
    )
    log_signal(action, ticker, "blocked", f"approve: regime_veto regime={regime_name} risk_on={reading.get('risk_on')}")
    return JSONResponse(
        status_code=409,
        content={
            "status": "refused",
            "reason": "regime_veto",
            "action": action,
            "ticker": ticker,
            "veto": True,
            "regime": dict(reading),
            "message": message,
        },
    )

# === GTC STOP RENEWAL (Alpaca's 90-day aged-order policy) ===
# Alpaca cancels every GTC order 90 days after it was created (at 4:15 pm ET on the order's
# `expires_at` date). Replacing an order does not help: the replacement inherits the old
# expires_at. So once a day, before the open, each live protective stop that is older than
# STOP_RENEW_AFTER_DAYS (or expires within STOP_RENEW_WITHIN_DAYS) is cancelled and immediately
# re-placed as a new GTC stop at the SAME stop price, same side, same quantity.
#
# Why cancel-then-place (not place-then-cancel): Alpaca will not accept a second sell order for
# shares that are already reserved by the old stop, so the new stop can only go in after the old
# one is confirmed cancelled. The gap is a second or two, and the job runs pre-market, when
# Alpaca stop orders cannot trigger anyway (they only trigger in regular hours), so the
# position is never exposed during a session in which the old stop could have fired.
#
# Fallbacks (modelled on HK Connection's guarded refresh):
#  - Price already through the stop before we start: leave the old stop alone (it is still live
#    and will fire at the open) and record it. Nothing is cancelled.
#  - The old stop filled while we were cancelling: nothing to re-place; recorded.
#  - The new stop is rejected because the price is through it: submit a DAY market exit for the
#    same quantity (exactly what the stop would have done; queued for the open if pre-market).
#  - Any other failure: the stop is saved as a pending repair (in SQLite, so it survives a
#    restart) and retried every minute until it is placed.
# Stop prices are never changed. No risk rule is read or changed here.
STOP_RENEW_AFTER_DAYS = 80
STOP_RENEW_WITHIN_DAYS = 10
STOP_RENEWAL_START_ET = dtime(9, 0)     # first try: pre-market
STOP_RENEWAL_LATEST_ET = dtime(15, 45)  # catch-up window if the app was down at 9:00
STOP_RENEWAL_LOOP_SECONDS = 60
STOP_CANCEL_WAIT_SECONDS = 5.0
STOP_RENEWAL_STATE = {"thread_started": False, "last_run_date": None, "last_run_at": None,
                      "last_result": None, "last_error": None}
STOP_RENEWAL_LOCK = threading.Lock()
RENEWABLE_STOP_STATUSES = ("new", "accepted", "partially_filled")  # live, active stops (not held legs)


def init_stop_renewal_db():
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS stop_renewals (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                time TEXT, symbol TEXT, side TEXT, qty INTEGER, stop_price REAL,
                old_order_id TEXT, new_order_id TEXT, result TEXT, detail TEXT
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS stop_renewal_pending (
                symbol TEXT PRIMARY KEY, side TEXT, qty INTEGER, stop_price REAL,
                old_order_id TEXT, since TEXT, attempts INTEGER, last_error TEXT
            )
        """)
        conn.commit()


def record_stop_renewal(symbol, side, qty, stop_price, old_id, new_id, result, detail=""):
    row = {"time": datetime.now(ET).isoformat(), "symbol": symbol, "side": side, "qty": qty,
           "stop_price": stop_price, "old_order_id": old_id, "new_order_id": new_id,
           "result": result, "detail": detail}
    print(f"STOP_RENEWAL {result} {symbol} {side} qty={qty} stop={stop_price} old={old_id} new={new_id} {detail}")
    try:
        with sqlite3.connect(DB_PATH) as conn:
            conn.execute(
                "INSERT INTO stop_renewals (time, symbol, side, qty, stop_price, old_order_id, new_order_id, result, detail)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (row["time"], symbol, side, qty, stop_price, old_id, new_id, result, detail))
            conn.commit()
    except Exception as e:
        print(f"LOG_ERROR record_stop_renewal failed: {e}")
    return row


def recent_stop_renewals(limit=20):
    try:
        with sqlite3.connect(DB_PATH) as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute("SELECT * FROM stop_renewals ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
            return [dict(r) for r in rows]
    except Exception:
        return []


def pending_stop_repairs():
    try:
        with sqlite3.connect(DB_PATH) as conn:
            conn.row_factory = sqlite3.Row
            return [dict(r) for r in conn.execute("SELECT * FROM stop_renewal_pending ORDER BY since").fetchall()]
    except Exception:
        return []


def save_pending_repair(symbol, side, qty, stop_price, old_id, error):
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("""
            INSERT INTO stop_renewal_pending (symbol, side, qty, stop_price, old_order_id, since, attempts, last_error)
            VALUES (?, ?, ?, ?, ?, ?, 1, ?)
            ON CONFLICT(symbol) DO UPDATE SET attempts = attempts + 1, last_error = excluded.last_error
        """, (symbol, side, qty, stop_price, old_id, datetime.now(ET).isoformat(), error))
        conn.commit()


def clear_pending_repair(symbol):
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("DELETE FROM stop_renewal_pending WHERE symbol = ?", (symbol,))
        conn.commit()


def _as_dt(value):
    """Order timestamps arrive as datetimes from alpaca-py; accept ISO strings too. Always tz-aware."""
    if value is None:
        return None
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except Exception:
            return None
    if not isinstance(value, datetime):
        return None
    if value.tzinfo is None:
        value = pytz.utc.localize(value)
    return value


def stop_renewal_due(order, now):
    """(due, info). Due when Alpaca will cancel it within STOP_RENEW_WITHIN_DAYS (expires_at),
    or, if expires_at is missing, when it was created at least STOP_RENEW_AFTER_DAYS ago."""
    expires = _as_dt(getattr(order, "expires_at", None))
    created = _as_dt(getattr(order, "created_at", None) or getattr(order, "submitted_at", None))
    info = {}
    if created is not None:
        info["age_days"] = round((now - created).total_seconds() / 86400.0, 1)
    if expires is not None:
        info["expires_at"] = expires.isoformat()
        info["days_to_expiry"] = round((expires - now).total_seconds() / 86400.0, 1)
        return info["days_to_expiry"] <= STOP_RENEW_WITHIN_DAYS, info
    if created is not None:
        return info["age_days"] >= STOP_RENEW_AFTER_DAYS, info
    return False, {"note": "no created_at/expires_at on order; cannot age it"}


def list_renewable_stops(client):
    """Live, active stop orders on the account (including OTO stop legs once the entry has filled)."""
    out, seen = [], set()
    for req in (GetOrdersRequest(status=QueryOrderStatus.OPEN, limit=500),
                GetOrdersRequest(status=QueryOrderStatus.OPEN, limit=500, nested=True)):
        try:
            orders = client.get_orders(req)
        except Exception:
            continue
        for o in _flatten_orders(orders):
            oid = str(getattr(o, "id", ""))
            if not oid or oid in seen:
                continue
            if not is_stop_order(o) or order_status_str(o) not in RENEWABLE_STOP_STATUSES:
                continue
            if is_hedge_symbol(getattr(o, "symbol", None)):
                continue   # hedge sleeve: no stop, never renewed
            seen.add(oid)
            out.append(o)
    return out


def latest_trade_price(ticker):
    try:
        from alpaca.data.historical import StockHistoricalDataClient
        from alpaca.data.requests import StockLatestTradeRequest
        data_client = StockHistoricalDataClient(get_alpaca_key(), get_alpaca_secret())
        trade = data_client.get_stock_latest_trade(StockLatestTradeRequest(symbol_or_symbols=ticker))
        return float(trade[ticker].price)
    except Exception:
        return None


def stop_is_through(side, price, stop_price):
    """True when the market is already at/through the stop (a sell stop at/above price, a buy stop at/below)."""
    if price is None or stop_price is None:
        return False
    return price <= stop_price if side == "sell" else price >= stop_price


def is_stop_through_market_error(err):
    text = str(err).lower()
    return "stop price" in text and any(k in text for k in (
        "must be less than", "must be greater than", "must not be greater", "must not be less",
        "base price", "current price", "market price"))


def wait_for_cancel(client, order_id, timeout=None, sleep=time_module.sleep):
    """Poll until the order is no longer live. Returns its final status string."""
    timeout = STOP_CANCEL_WAIT_SECONDS if timeout is None else timeout
    waited = 0.0
    status = "unknown"
    while True:
        try:
            status = order_status_str(client.get_order_by_id(order_id))
        except Exception:
            status = "unknown"
        if status in ("canceled", "cancelled", "filled", "expired", "replaced", "rejected"):
            return status
        if waited >= timeout:
            return status
        sleep(0.25)
        waited += 0.25


def build_renewal_stop(symbol, side, qty, stop_price):
    return StopOrderRequest(
        symbol=symbol, qty=qty, side=OrderSide.SELL if side == "sell" else OrderSide.BUY,
        time_in_force=TimeInForce.GTC, stop_price=round(float(stop_price), 2),
    )


def place_renewal_stop(client, symbol, side, qty, stop_price, old_id, context="renewal"):
    """Place the replacement GTC stop, with the fallbacks described above. Returns a result row."""
    last_err = None
    for _ in range(2):
        try:
            new = client.submit_order(build_renewal_stop(symbol, side, qty, stop_price))
            clear_pending_repair(symbol)
            return record_stop_renewal(symbol, side, qty, stop_price, old_id, str(getattr(new, "id", "")),
                                       "renewed" if context == "renewal" else "repaired")
        except Exception as e:
            last_err = e
            px = latest_trade_price(symbol)
            if is_stop_through_market_error(e) or stop_is_through(side, px, stop_price):
                try:
                    exit_order = client.submit_order(MarketOrderRequest(
                        symbol=symbol, qty=qty, side=OrderSide.SELL if side == "sell" else OrderSide.BUY,
                        time_in_force=TimeInForce.DAY))
                    clear_pending_repair(symbol)
                    return record_stop_renewal(symbol, side, qty, stop_price, old_id, str(getattr(exit_order, "id", "")),
                                               "stop_through_market_exit",
                                               f"new stop rejected ({e}); last={px}; market exit submitted")
                except Exception as e2:
                    last_err = e2
                    break
    save_pending_repair(symbol, side, qty, stop_price, old_id, str(last_err))
    return record_stop_renewal(symbol, side, qty, stop_price, old_id, None, "place_failed_pending_retry", str(last_err))


def renew_stop(client, order, now, sleep=time_module.sleep):
    symbol = str(getattr(order, "symbol", "")).upper()
    side = order_side_str(order)
    old_id = str(getattr(order, "id", ""))
    try:
        stop_price = float(getattr(order, "stop_price", None))
        qty = int(round(float(getattr(order, "qty", 0) or 0) - float(getattr(order, "filled_qty", 0) or 0)))
    except Exception:
        return record_stop_renewal(symbol, side, None, None, old_id, None, "skipped_bad_order", "missing qty/stop_price")
    held = get_position_qty(client, symbol)
    if (side == "sell" and held <= 0) or (side == "buy" and held >= 0):
        return record_stop_renewal(symbol, side, qty, stop_price, old_id, None, "skipped_no_position")
    qty = min(qty, int(abs(held)))
    if qty <= 0:
        return record_stop_renewal(symbol, side, qty, stop_price, old_id, None, "skipped_zero_qty")
    px = latest_trade_price(symbol)
    if stop_is_through(side, px, stop_price):
        # Old stop is still live and will trigger at the open: do not cancel it.
        return record_stop_renewal(symbol, side, qty, stop_price, old_id, None, "skipped_price_through_stop",
                                   f"last={px}; existing stop left in place")
    try:
        client.cancel_order_by_id(old_id)
    except Exception as e:
        st = wait_for_cancel(client, old_id, timeout=0, sleep=sleep)
        if st == "filled":
            return record_stop_renewal(symbol, side, qty, stop_price, old_id, None, "old_stop_filled")
        if st not in ("canceled", "cancelled", "expired"):
            return record_stop_renewal(symbol, side, qty, stop_price, old_id, None, "cancel_failed_left_in_place", str(e))
    st = wait_for_cancel(client, old_id, sleep=sleep)
    if st == "filled":
        return record_stop_renewal(symbol, side, qty, stop_price, old_id, None, "old_stop_filled")
    held = get_position_qty(client, symbol)  # re-check: a fill may have happened while cancelling
    if (side == "sell" and held <= 0) or (side == "buy" and held >= 0):
        return record_stop_renewal(symbol, side, qty, stop_price, old_id, None, "position_closed_during_renewal")
    qty = min(qty, int(abs(held)))
    return place_renewal_stop(client, symbol, side, qty, stop_price, old_id)


def run_stop_renewal(client=None, now=None, sleep=time_module.sleep):
    """Renew every due stop once. Safe to call repeatedly (fresh stops are simply not due)."""
    with STOP_RENEWAL_LOCK:
        client = client or get_trading_client()
        now = now or datetime.now(ET)
        results, checked = [], 0
        for o in list_renewable_stops(client):
            checked += 1
            due, info = stop_renewal_due(o, now)
            if not due:
                continue
            try:
                row = renew_stop(client, o, now, sleep=sleep)
            except Exception as e:
                row = record_stop_renewal(str(getattr(o, "symbol", "")), order_side_str(o), None,
                                          getattr(o, "stop_price", None), str(getattr(o, "id", "")), None,
                                          "error", str(e))
            row.update(info)
            results.append(row)
        summary = {"at": now.isoformat(), "stops_checked": checked, "renewed_or_handled": len(results),
                   "results": results}
        STOP_RENEWAL_STATE["last_result"] = summary
        STOP_RENEWAL_STATE["last_run_at"] = now.isoformat()
        return summary


def retry_pending_repairs(client=None, sleep=time_module.sleep):
    pending = pending_stop_repairs()
    if not pending:
        return []
    out = []
    with STOP_RENEWAL_LOCK:
        client = client or get_trading_client()
        for p in pending:
            if is_hedge_symbol(p["symbol"]):
                clear_pending_repair(p["symbol"])
                continue
            held = get_position_qty(client, p["symbol"])
            if (p["side"] == "sell" and held <= 0) or (p["side"] == "buy" and held >= 0):
                clear_pending_repair(p["symbol"])
                out.append(record_stop_renewal(p["symbol"], p["side"], p["qty"], p["stop_price"],
                                               p["old_order_id"], None, "repair_dropped_no_position"))
                continue
            qty = min(int(p["qty"]), int(abs(held)))
            out.append(place_renewal_stop(client, p["symbol"], p["side"], qty, p["stop_price"],
                                          p["old_order_id"], context="repair"))
    return out


def stop_renewal_tick(now=None, client=None):
    """One scheduler step: retry any pending repairs, then run the daily renewal if it is due."""
    now = now or datetime.now(ET)
    ran = []
    try:
        if pending_stop_repairs():
            retry_pending_repairs(client)
            ran.append("repairs")
        today = now.date().isoformat()
        if (now.weekday() < 5 and STOP_RENEWAL_STATE["last_run_date"] != today
                and STOP_RENEWAL_START_ET <= now.time() <= STOP_RENEWAL_LATEST_ET):
            STOP_RENEWAL_STATE["last_run_date"] = today
            run_stop_renewal(client, now)
            ran.append("renewal")
        STOP_RENEWAL_STATE["last_error"] = None
    except Exception as e:
        STOP_RENEWAL_STATE["last_error"] = f"{type(e).__name__}: {e}"
        print(f"STOP_RENEWAL tick failed: {e}")
    return ran


def _stop_renewal_loop():
    while True:
        stop_renewal_tick()
        time_module.sleep(STOP_RENEWAL_LOOP_SECONDS)


def start_stop_renewal_thread():
    if STOP_RENEWAL_STATE["thread_started"]:
        return None
    t = threading.Thread(target=_stop_renewal_loop, name="stop-renewal", daemon=True)
    t.start()
    STOP_RENEWAL_STATE["thread_started"] = True
    return t


# === EXIT CHECKS (BEGIN) ===
# In-app replacement for the Grok Bot exit routine: once after the open and once at about 2 PM ET,
# every open LONG position is checked against three exits, and a market SELL is sent if one applies:
#   - stop       : last price at/below the position's stop AND no broker stop is working.
#                  If a broker stop is working we do nothing: the broker stop fires on its own, and
#                  sending our own sell as well could race it and sell twice.
#   - target_2R  : last price at/above entry + 2 x (entry - ORIGINAL stop at entry).
#   - time_stop  : the position has been held for 10 full trading sessions (sessions after the entry
#                  day, not counting today), i.e. the sell goes out at the first check after the close
#                  of the 10th session. This is the routine's own definition (JNJ: entered Oct 29,
#                  10th session Nov 12, sold the morning of Nov 13; ORLY: 10th session Nov 27, flagged
#                  for Mon Nov 30).
# Before a target or time-stop sell, the working broker stop(s) for those shares are cancelled and
# confirmed cancelled (if one filled meanwhile, nothing is sold). If our sell is then rejected (at
# submit, or a moment later after Alpaca first accepted it), the GTC stop is put back at the ORIGINAL
# stop price for any remaining shares, so a position is never left without its stop.
# After a sell is accepted, a short follow-up poll (see EXIT_SELL_FOLLOWUP_SECONDS) watches it in a
# background job — it does not block the FastAPI event loop. At the start of the next check, any long
# with no working stop and no live exit sell also gets its stop restored (unless the last price is
# already at or below the stop, in which case the stop-fallback sell handles it).
#
# Sell-only: this code path submits only SELL orders for at most the long quantity held. It never
# buys, never shorts, never covers, and skips short positions entirely.
# Flag: EXIT_CHECKS_ENABLED (default off). When off, the same checks run as a read-only preview
# ("would_exit" / "would_restore_stop") and nothing is cancelled or submitted.
# The market must be open to send a sell. The 3% daily-loss halt does NOT block these in-app sell-only
# exits (2R target, 10-day time stop, and the stop fallback). New buys stay blocked by the halt on
# /approve exactly as before. A halted day is recorded on the exit row and the run summary
# (halted_day: true).
# No risk rule is read for sizing or changed here.
EXIT_TARGET_R = 2.0
EXIT_TIME_STOP_SESSIONS = 10
EXIT_MORNING_ET = dtime(9, 45)
EXIT_AFTERNOON_ET = dtime(14, 0)
EXIT_MIN_AFTER_OPEN_MIN = 15       # never earlier than 15 min after the open
EXIT_EARLY_CLOSE_LEAD_MIN = 15     # on an early close, the afternoon check runs 15 min before the close
EXIT_LAST_CALL_MIN = 5             # no new check starts in the last 5 min of the session
EXIT_LOOP_SECONDS = 30
EXIT_ORDER_PREFIX = "a200x"
EXIT_RESTORE_PREFIX = "a200xr"
EXIT_SELL_FOLLOWUP_SECONDS = 45   # poll an accepted exit sell this long for a late reject/cancel/expire
EXIT_SELL_FOLLOWUP_POLL = 2.0     # seconds between follow-up polls
EXIT_CHECK_STATE = {"thread_started": False, "followup_thread_started": False,
                    "last_run_at": None, "last_slot": None,
                    "last_result": None, "last_error": None, "schedule_today": None}
EXIT_FOLLOWUPS = []               # accepted exit sells waiting for a late-reject check
EXIT_FOLLOWUP_LOCK = threading.Lock()
LIVE_ORDER_STATUSES = ("new", "accepted", "pending_new", "partially_filled", "held",
                       "accepted_for_bidding", "pending_replace", "pending_cancel", "calculated")
DEAD_ORDER_STATUSES = ("canceled", "cancelled", "expired", "rejected", "replaced", "done_for_day")


def exit_checks_enabled():
    return os.getenv("EXIT_CHECKS_ENABLED", "false").strip().lower() in ("true", "1", "yes", "on")


def init_exit_checks_db():
    with sqlite3.connect(DB_PATH) as conn:
        # One row per position (keyed by its entry), written when a buy is approved or, for positions
        # opened before this table existed, derived once from Alpaca and then kept.
        conn.execute("""
            CREATE TABLE IF NOT EXISTS position_plans (
                entry_key TEXT PRIMARY KEY, symbol TEXT, entry_order_id TEXT, entry_date TEXT,
                entry_price REAL, original_stop REAL, target REAL, source TEXT, status TEXT,
                created_at TEXT, updated_at TEXT
            )
        """)
        # One row per exit attempt. UNIQUE client_order_id = the broker-side dedupe key.
        conn.execute("""
            CREATE TABLE IF NOT EXISTS exits (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                entry_key TEXT, attempt INTEGER, client_order_id TEXT UNIQUE,
                symbol TEXT, qty INTEGER, reason TEXT, trigger_price REAL, stop_price REAL, target REAL,
                order_id TEXT, status TEXT, fill_price REAL, time TEXT, updated_at TEXT, detail TEXT,
                halted_day INTEGER DEFAULT 0, stop_restored INTEGER DEFAULT 0,
                restore_order_id TEXT, restore_qty INTEGER
            )
        """)
        _ensure_exit_columns(conn)
        _ensure_plan_columns(conn)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS exit_check_runs (
                run_date TEXT, slot TEXT, started_at TEXT, finished_at TEXT, enabled INTEGER, summary TEXT,
                PRIMARY KEY (run_date, slot)
            )
        """)
        conn.commit()


def _ensure_exit_columns(conn):
    """Add columns introduced after the first deploy, so an existing ledger keeps working."""
    cols = {row[1] for row in conn.execute("PRAGMA table_info(exits)").fetchall()}
    for name, decl in (
        ("halted_day", "INTEGER DEFAULT 0"),
        ("stop_restored", "INTEGER DEFAULT 0"),
        ("restore_order_id", "TEXT"),
        ("restore_qty", "INTEGER"),
    ):
        if name not in cols:
            conn.execute(f"ALTER TABLE exits ADD COLUMN {name} {decl}")


def _ensure_plan_columns(conn):
    """Columns added for autonomy-mode plans (own target and time exit, era tag)."""
    cols = {row[1] for row in conn.execute("PRAGMA table_info(position_plans)").fetchall()}
    for name, decl in (
        ("time_exit_sessions", "INTEGER"),
        ("mode", "TEXT"),
    ):
        if name not in cols:
            conn.execute(f"ALTER TABLE position_plans ADD COLUMN {name} {decl}")


def _db_rows(sql, args=()):
    with sqlite3.connect(DB_PATH) as conn:
        conn.row_factory = sqlite3.Row
        return [dict(r) for r in conn.execute(sql, args).fetchall()]


def _db_exec(sql, args=()):
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(sql, args)
        conn.commit()


def target_price(entry, stop, r_multiple=EXIT_TARGET_R):
    if entry is None or stop is None or entry <= stop:
        return None
    return round(entry + r_multiple * (entry - stop), 2)


def save_plan(entry_key, symbol, entry_order_id, entry_date, entry_price, original_stop, source, status="open",
              target=None, time_exit_sessions=None, mode=None):
    now = datetime.now(ET).isoformat()
    tgt = target if target is not None else target_price(entry_price, original_stop)
    mode = mode or ("autonomy" if source == "autonomy" else "rules")
    # Ensure newer columns exist on a ledger created before this deploy.
    with sqlite3.connect(DB_PATH) as conn:
        _ensure_plan_columns(conn)
        conn.commit()
    _db_exec("""
        INSERT INTO position_plans (entry_key, symbol, entry_order_id, entry_date, entry_price, original_stop,
                                    target, source, status, created_at, updated_at, time_exit_sessions, mode)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(entry_key) DO UPDATE SET entry_date = excluded.entry_date, entry_price = excluded.entry_price,
            original_stop = excluded.original_stop, target = excluded.target, source = excluded.source,
            status = excluded.status, updated_at = excluded.updated_at,
            time_exit_sessions = excluded.time_exit_sessions, mode = excluded.mode
    """, (entry_key, symbol, entry_order_id, entry_date, entry_price, original_stop, tgt, source, status, now, now,
          time_exit_sessions, mode))
    return get_plan(entry_key)


def get_plan(entry_key):
    rows = _db_rows("SELECT * FROM position_plans WHERE entry_key = ?", (entry_key,))
    return rows[0] if rows else None


def open_plan_for(symbol):
    rows = _db_rows("SELECT * FROM position_plans WHERE symbol = ? AND status IN ('open', 'approved', 'exiting') "
                    "ORDER BY created_at DESC LIMIT 1", (symbol,))
    return rows[0] if rows else None


def record_entry_plan(symbol, order_id, ref_price, stop):
    """Called right after /approve submits a buy. Never raises (the buy response must not change)."""
    try:
        entry_key = str(order_id)
        save_plan(entry_key, symbol.upper(), entry_key, datetime.now(ET).date().isoformat(),
                  float(ref_price), float(stop), "approve", status="approved")
    except Exception as e:
        print(f"LOG_ERROR record_entry_plan failed: {e}")


def _fill_date_et(order):
    filled = _as_dt(getattr(order, "filled_at", None))
    return filled.astimezone(ET).date().isoformat() if filled else None


def _f(value):
    try:
        return float(value) if value is not None and value != "" else None
    except Exception:
        return None


def list_live_orders(client, symbol):
    """Every live order for a symbol (open query, flat and nested), de-duplicated."""
    out, seen = [], set()
    for req in (GetOrdersRequest(status=QueryOrderStatus.OPEN, symbols=[symbol]),
                GetOrdersRequest(status=QueryOrderStatus.OPEN, symbols=[symbol], nested=True)):
        try:
            orders = client.get_orders(req)
        except Exception:
            continue
        for o in _flatten_orders(orders):
            oid = str(getattr(o, "id", ""))
            if not oid or oid in seen:
                continue
            if str(getattr(o, "symbol", symbol) or symbol).upper() != symbol.upper():
                continue
            if order_status_str(o) not in LIVE_ORDER_STATUSES:
                continue
            seen.add(oid)
            out.append(o)
    return out


def working_sell_stops(live_orders):
    return [o for o in live_orders if is_stop_order(o) and order_side_str(o) == "sell"
            and order_status_str(o) not in ("held",)]


def open_non_stop_sells(live_orders):
    return [o for o in live_orders if not is_stop_order(o) and order_side_str(o) == "sell"]


def derive_legacy_plan(client, symbol, position, live_orders, persist=True):
    """Position opened before this deploy (no saved plan): rebuild it from Alpaca.
    entry date/order = the most recent FILLED buy for the symbol; entry price = Alpaca's average entry
    price for the position; original stop = that buy's OTO stop leg if Alpaca still lists it, else the
    current working stop (stop renewal never changes the price, so they are the same number)."""
    buys = []
    try:
        orders = client.get_orders(GetOrdersRequest(status=QueryOrderStatus.CLOSED, symbols=[symbol],
                                                    nested=True, limit=200))
    except Exception:
        orders = []
    for o in orders or []:
        if order_side_str(o) == "buy" and order_status_str(o) == "filled" and _as_dt(getattr(o, "filled_at", None)):
            buys.append(o)
    buys.sort(key=lambda o: _as_dt(o.filled_at))
    entry = buys[-1] if buys else None
    stop, source = None, "derived_no_stop"
    if entry is not None:
        for leg in getattr(entry, "legs", None) or []:
            if is_stop_order(leg) and _f(getattr(leg, "stop_price", None)):
                stop, source = _f(leg.stop_price), "derived_oto_leg"
                break
    if stop is None:
        stops = working_sell_stops(live_orders)
        if stops and _f(getattr(stops[0], "stop_price", None)):
            stop, source = _f(stops[0].stop_price), "derived_working_stop"
    entry_price = _f(getattr(position, "avg_entry_price", None))
    if entry is not None:
        entry_key, entry_order_id, entry_date = str(entry.id), str(entry.id), _fill_date_et(entry)
    else:
        entry_key, entry_order_id, entry_date = f"{symbol}:unknown-entry", None, None
        source += "_no_entry_order"
    plan = {"entry_key": entry_key, "symbol": symbol, "entry_order_id": entry_order_id, "entry_date": entry_date,
            "entry_price": entry_price, "original_stop": stop, "target": target_price(entry_price, stop),
            "source": source, "status": "open"}
    if persist:
        plan = save_plan(entry_key, symbol, entry_order_id, entry_date, entry_price, stop, source) or plan
    return plan


def resolve_plan(client, symbol, position, live_orders, persist=True):
    plan = open_plan_for(symbol)
    if plan and plan["status"] == "approved" and plan.get("entry_order_id"):
        # Confirm the approved buy actually filled; switch to the real fill price and fill date.
        try:
            o = client.get_order_by_id(plan["entry_order_id"])
            st = order_status_str(o)
        except Exception:
            o, st = None, "unknown"
        if st == "filled" and _f(getattr(o, "filled_avg_price", None)):
            fill = _f(o.filled_avg_price)
            date = _fill_date_et(o) or plan["entry_date"]
            if persist:
                plan = save_plan(plan["entry_key"], symbol, plan["entry_order_id"], date, fill,
                                 plan["original_stop"], "approve_fill")
            else:
                plan = dict(plan, entry_price=fill, entry_date=date, status="open", source="approve_fill",
                            target=target_price(fill, plan["original_stop"]))
        elif st in DEAD_ORDER_STATUSES:
            if persist:
                _db_exec("UPDATE position_plans SET status = 'void', updated_at = ? WHERE entry_key = ?",
                         (datetime.now(ET).isoformat(), plan["entry_key"]))
            plan = None
    if plan is None:
        plan = derive_legacy_plan(client, symbol, position, live_orders, persist=persist)
    return plan


def trading_dates_between(client, start_exclusive, end_exclusive):
    """Trading dates d with start < d < end, from Alpaca's calendar (holidays excluded)."""
    from alpaca.trading.requests import GetCalendarRequest
    from datetime import date as _date
    s = _date.fromisoformat(start_exclusive) + timedelta(days=1)
    e = end_exclusive - timedelta(days=1)
    if e < s:
        return []
    cal = client.get_calendar(GetCalendarRequest(start=s, end=e))
    return [c.date for c in cal or [] if s <= c.date <= e]


def evaluate_position(client, position, plan, live_orders, today, price):
    """Pure decision: which exit (if any) applies. No orders."""
    symbol = str(position.symbol).upper()
    stops = working_sell_stops(live_orders)
    stop = plan.get("original_stop")
    if stop is None and stops and _f(getattr(stops[0], "stop_price", None)):
        stop = _f(stops[0].stop_price)   # no saved stop: use the working broker stop's price
    tgt = plan.get("target")
    sessions = None
    if plan.get("entry_date"):
        sessions = len(trading_dates_between(client, plan["entry_date"], today))
    is_autonomy = (plan.get("mode") == "autonomy") or (plan.get("source") == "autonomy")
    time_needed = plan.get("time_exit_sessions")
    if time_needed is None and not is_autonomy:
        time_needed = EXIT_TIME_STOP_SESSIONS
    elif time_needed is not None:
        try:
            time_needed = int(time_needed)
        except Exception:
            time_needed = None
    d = {"symbol": symbol, "qty": int(float(position.qty)), "entry_key": plan["entry_key"],
         "entry_date": plan.get("entry_date"), "entry_price": plan.get("entry_price"), "stop": stop,
         "target": tgt, "sessions_held": sessions, "last_price": price, "plan_source": plan.get("source"),
         "broker_stop_working": bool(stops), "reason": None, "mode": plan.get("mode") or ("autonomy" if is_autonomy else "rules")}
    if price is not None and stop is not None and price <= stop:
        d["reason"] = "stop"
    elif price is not None and tgt is not None and price >= tgt:
        d["reason"] = "target" if is_autonomy else "target_2R"
    elif sessions is not None and time_needed is not None and sessions >= time_needed:
        d["reason"] = "time_stop"
    return d


def latest_exit_for(entry_key):
    """Latest actual exit sell for this entry. Ignores stop-restore rows so a safety-net restore
    cannot look like an in-flight exit and block a later target, time-stop or stop-fallback sell."""
    rows = _db_rows("SELECT * FROM exits WHERE entry_key = ? AND IFNULL(reason, '') IN ('stop','target_2R','target','time_stop') "
                    "ORDER BY attempt DESC LIMIT 1", (entry_key,))
    return rows[0] if rows else None


def exit_client_order_id(entry_key, attempt):
    safe = "".join(ch for ch in str(entry_key) if ch.isalnum() or ch in "-_")[:80]
    return f"{EXIT_ORDER_PREFIX}-{safe}-a{attempt}"


def update_exit(client_order_id, **fields):
    fields["updated_at"] = datetime.now(ET).isoformat()
    cols = ", ".join(f"{k} = ?" for k in fields)
    _db_exec(f"UPDATE exits SET {cols} WHERE client_order_id = ?", tuple(fields.values()) + (client_order_id,))


def refresh_exit_order(client, row):
    """Pull the broker's status and fill price for a recorded exit. Returns the order status string."""
    order = None
    try:
        if row.get("order_id"):
            order = client.get_order_by_id(row["order_id"])
        else:
            order = client.get_order_by_client_id(row["client_order_id"])
    except Exception:
        order = None
    if order is None:
        return None
    st = order_status_str(order)
    update_exit(row["client_order_id"], order_id=str(getattr(order, "id", "") or row.get("order_id") or ""),
                status=st, fill_price=_f(getattr(order, "filled_avg_price", None)))
    return st


def _submit_exit_sell(client, symbol, qty, held_long, client_order_id):
    """The only order-placing call for exits. SELL, market, DAY, at most the long quantity held."""
    if held_long <= 0 or qty <= 0 or qty > held_long:
        raise ValueError(f"exit sell refused: qty={qty} held_long={held_long}")
    req = MarketOrderRequest(symbol=symbol, qty=qty, side=OrderSide.SELL, time_in_force=TimeInForce.DAY,
                             client_order_id=client_order_id)
    assert req.side == OrderSide.SELL
    return client.submit_order(req)


def _restore_stops(client, symbol, cancelled):
    """Put cancelled stop(s) back at the same price after a failed exit, so the shares stay protected."""
    held = int(get_position_qty(client, symbol))
    for o in cancelled:
        if held <= 0:
            break
        qty = min(held, int(round((_f(o.qty) or 0) - (_f(getattr(o, "filled_qty", 0)) or 0))))
        if qty <= 0:
            continue
        try:
            place_renewal_stop(client, symbol, "sell", qty, _f(o.stop_price), str(o.id), context="exit_restore")
        except Exception as e:
            print(f"EXIT_CHECK restore stop failed {symbol}: {e}")


def restore_stop_client_order_id(entry_key, attempt):
    """Deterministic, unique, and within Alpaca's 48-character client_order_id limit."""
    suffix = f"-r{attempt}"
    prefix = f"{EXIT_RESTORE_PREFIX}-"
    safe = "".join(ch for ch in str(entry_key) if ch.isalnum() or ch in "-_")
    safe = safe[: max(1, 48 - len(prefix) - len(suffix))]
    return f"{prefix}{safe}{suffix}"


def _next_restore_client_order_id(client, entry_key):
    """Return (client_order_id, attempt), or (None, attempt) if a live restore order is already there."""
    for attempt in range(1, 51):
        coid = restore_stop_client_order_id(entry_key, attempt)
        try:
            order = client.get_order_by_client_id(coid)
        except Exception:
            return coid, attempt
        if order_status_str(order) in LIVE_ORDER_STATUSES:
            return None, attempt
    return None, 50


def place_restored_stop(client, symbol, qty, stop_price, entry_key):
    """Place one GTC SELL stop at the original stop price for the remaining long qty.
    Idempotent: does nothing if a working stop or a live exit sell is already there, or if a restore
    with our deterministic client_order_id is already live. Sell-only; never falls through to a
    market exit (the stop-fallback path handles a price already through the stop)."""
    if is_hedge_symbol(symbol):
        return {"outcome": "skipped", "detail": "hedge_sleeve_no_stop", "qty": 0}
    held = int(get_position_qty(client, symbol))
    if held <= 0:
        return {"outcome": "skipped", "detail": "no_long_position", "qty": 0}
    live = list_live_orders(client, symbol)
    if working_sell_stops(live):
        return {"outcome": "skipped", "detail": "already_protected", "qty": 0}
    if open_non_stop_sells(live):
        return {"outcome": "skipped", "detail": "open_sell_order_exists", "qty": 0}
    qty = min(int(qty or 0) or held, held)
    if qty <= 0 or stop_price is None:
        return {"outcome": "skipped", "detail": "missing_qty_or_stop", "qty": 0}
    coid, attempt = _next_restore_client_order_id(client, entry_key)
    if coid is None:
        return {"outcome": "skipped", "detail": f"restore_already_live (attempt {attempt})", "qty": 0}
    req = StopOrderRequest(symbol=symbol, qty=qty, side=OrderSide.SELL, time_in_force=TimeInForce.GTC,
                           stop_price=round(float(stop_price), 2), client_order_id=coid)
    assert req.side == OrderSide.SELL
    try:
        order = client.submit_order(req)
    except Exception as e:
        print(f"EXIT_CHECK restore stop failed {symbol}: {e}")
        return {"outcome": "error", "detail": f"restore_failed: {e}", "qty": qty, "client_order_id": coid}
    oid = str(getattr(order, "id", "") or "")
    return {"outcome": "restored", "detail": f"restored GTC stop {oid} client_order_id {coid} qty={qty} stop={stop_price}",
            "qty": qty, "order_id": oid, "client_order_id": coid, "stop_price": float(stop_price)}


REDUCING_SELL_PREFIX = "a200s"


def reducing_sell_client_order_id(symbol, nonce=None):
    """Deterministic-enough, unique, within Alpaca's 48-character client_order_id limit."""
    import secrets as _secrets
    tag = nonce or _secrets.token_hex(4)
    safe = "".join(ch for ch in str(symbol) if ch.isalnum())[:8] or "X"
    return f"{REDUCING_SELL_PREFIX}-{safe}-{tag}"[:48]


def enqueue_reducing_sell_followup(client_order_id, order_id, symbol, stop_price, entry_key,
                                   held_before=None, sell_qty=None):
    """Watch a sell that cancelled a GTC stop (partial or full) and restore the stop for
    whatever shares remain after the sell fills, or put it back if the sell is later rejected."""
    if stop_price is None or not client_order_id:
        return
    if is_hedge_symbol(symbol):
        return   # hedge sleeve has no stop to restore
    enqueue_exit_followup({
        "kind": "reducing_sell_restore",
        "client_order_id": client_order_id,
        "order_id": order_id,
        "symbol": symbol,
        "stop_price": stop_price,
        "entry_key": entry_key or f"approve:{symbol}",
        "held_before": held_before,
        "sell_qty": sell_qty,
        "started_mono": time_module.monotonic(),
        "timeout": EXIT_SELL_FOLLOWUP_SECONDS,
    })


def handle_reducing_sell_followup(client, job):
    """After a sell that cancelled the working GTC stop: restore it for remaining shares.

    - Sell still live: keep waiting.
    - Sell filled (or position gone): put the original stop back on any leftover long shares.
    - Sell rejected / cancelled / expired: put the original stop back on whatever is still held.
    Never places a second stop when one is already working (place_restored_stop is idempotent).
    """
    symbol = job["symbol"]
    if is_hedge_symbol(symbol):
        return {"done": True, "detail": "hedge_sleeve_no_stop"}
    try:
        if job.get("order_id"):
            order = client.get_order_by_id(job["order_id"])
        else:
            order = client.get_order_by_client_id(job["client_order_id"])
    except Exception:
        order = None
    if order is None:
        return {"done": False, "detail": "order_not_found"}
    st = order_status_str(order)
    held = int(get_position_qty(client, symbol))
    if st in LIVE_ORDER_STATUSES and held > 0 and not _exit_sell_is_fully_filled(order, held):
        return {"done": False, "detail": f"still_live status={st}", "status": st}
    if held <= 0:
        return {"done": True, "detail": f"position_closed status={st}", "status": st}
    if st in LIVE_ORDER_STATUSES and not _exit_sell_is_fully_filled(order, held):
        return {"done": False, "detail": f"still_live status={st}", "status": st}
    # Filled (partial or full, with shares left) or dead (rejected/cancelled/expired): restore.
    result = place_restored_stop(client, symbol, held, job.get("stop_price"), job["entry_key"])
    detail = f"reducing_sell status={st} filled_qty={_order_filled_qty(order) if order else 0} held={held} {result.get('detail')}"
    print(f"STOP_RESTORE {symbol} {detail}")
    return {"done": True, "detail": detail, "status": st, "restore": result}


def enqueue_exit_followup(job):
    with EXIT_FOLLOWUP_LOCK:
        if any(j.get("client_order_id") == job.get("client_order_id") for j in EXIT_FOLLOWUPS):
            return
        EXIT_FOLLOWUPS.append(job)


def _order_filled_qty(order):
    return int(round(_f(getattr(order, "filled_qty", 0)) or 0))


def _exit_sell_is_fully_filled(order, held):
    st = order_status_str(order)
    filled = _order_filled_qty(order)
    qty = int(round(_f(getattr(order, "qty", 0)) or 0))
    if st == "filled":
        return True
    if qty and filled >= qty:
        return True
    if held <= 0 and filled > 0:
        return True
    return False


def _apply_restore_to_exit_row(coid, result, suffix):
    fields = {"detail": suffix}
    if result.get("outcome") == "restored":
        fields["stop_restored"] = 1
        fields["restore_order_id"] = result.get("order_id") or ""
        fields["restore_qty"] = result.get("qty") or 0
    update_exit(coid, **fields)


def handle_exit_sell_followup(client, job):
    """One look at an accepted exit sell. If it has since died unfilled or partly filled, restore the stop."""
    coid = job["client_order_id"]
    symbol = job["symbol"]
    row = None
    rows = _db_rows("SELECT * FROM exits WHERE client_order_id = ?", (coid,))
    row = rows[0] if rows else None
    try:
        if job.get("order_id"):
            order = client.get_order_by_id(job["order_id"])
        else:
            order = client.get_order_by_client_id(coid)
    except Exception:
        order = None
    if order is None:
        return {"done": False, "detail": "order_not_found"}
    st = order_status_str(order)
    if row is not None:
        update_exit(coid, order_id=str(getattr(order, "id", "") or row.get("order_id") or ""),
                    status=st, fill_price=_f(getattr(order, "filled_avg_price", None)))
    held = int(get_position_qty(client, symbol))
    if _exit_sell_is_fully_filled(order, held):
        return {"done": True, "detail": f"exit_filled status={st}", "status": st}
    if st in LIVE_ORDER_STATUSES:
        return {"done": False, "detail": f"still_live status={st}", "status": st}
    if st not in ("rejected", "canceled", "cancelled", "expired"):
        return {"done": False, "detail": f"unhandled status={st}", "status": st}
    if held <= 0:
        return {"done": True, "detail": f"late_{st}_no_position", "status": st}
    result = place_restored_stop(client, symbol, held, job.get("stop_price"), job["entry_key"])
    suffix = f"late_{st} filled_qty={_order_filled_qty(order)} held={held} {result['detail']}"
    if row is not None:
        prior = row.get("detail") or ""
        _apply_restore_to_exit_row(coid, result, f"{prior}; {suffix}".strip("; "))
    print(f"EXIT_CHECK followup {symbol} {suffix}")
    return {"done": True, "detail": suffix, "status": st, "restore": result}


def process_exit_followups(client=None, sleep=time_module.sleep):
    """One pass over pending accepted exit sells. The follow-up thread (and each exit_check_tick)
    calls this often; it never waits out the window in place, so it does not block a check slot
    or the event loop. sleep is accepted for the same signature as the other exit helpers."""
    del sleep  # kept in the signature so callers can pass the same sleep= they use elsewhere
    with EXIT_FOLLOWUP_LOCK:
        jobs = list(EXIT_FOLLOWUPS)
    if not jobs:
        return []
    client = client or get_trading_client()
    now = time_module.monotonic()
    finished, results = [], []
    for job in jobs:
        if job.get("kind") == "reducing_sell_restore":
            outcome = handle_reducing_sell_followup(client, job)
        else:
            outcome = handle_exit_sell_followup(client, job)
        outcome["client_order_id"] = job.get("client_order_id")
        outcome["symbol"] = job.get("symbol")
        started = job.get("started_mono")
        if started is None:
            started = now
            job["started_mono"] = started
        timed_out = (now - started) >= job.get("timeout", EXIT_SELL_FOLLOWUP_SECONDS)
        if outcome.get("done"):
            finished.append(job)
            results.append(outcome)
            continue
        if timed_out:
            # Sell still live (or unhandled) after the window: leave it, do not place a second sell.
            outcome["detail"] = f"followup_timed_out_{outcome.get('detail')}"
            finished.append(job)
            results.append(outcome)
            continue
        results.append(outcome)
    if finished:
        done_ids = {j.get("client_order_id") for j in finished}
        with EXIT_FOLLOWUP_LOCK:
            EXIT_FOLLOWUPS[:] = [j for j in EXIT_FOLLOWUPS if j.get("client_order_id") not in done_ids]
    return results


def _followup_loop():
    while True:
        try:
            if EXIT_FOLLOWUPS:
                process_exit_followups()
        except Exception as e:
            print(f"EXIT_CHECK followup loop failed: {e}")
        time_module.sleep(EXIT_SELL_FOLLOWUP_POLL)


def start_exit_followup_thread():
    if EXIT_CHECK_STATE["followup_thread_started"]:
        return None
    t = threading.Thread(target=_followup_loop, name="exit-followups", daemon=True)
    t.start()
    EXIT_CHECK_STATE["followup_thread_started"] = True
    return t


def restore_missing_stops(client, positions, enabled, summary):
    """Safety net at the start of a check: a long with no working stop and no live exit sell gets
    its GTC stop put back at the original stop price, unless the last price is already at or below
    the stop (the stop-fallback sell handles that). Dry run reports would_restore_stop only."""
    for p in positions:
        symbol = str(p.symbol).upper()
        try:
            qty = float(p.qty)
        except Exception:
            qty = 0
        if qty <= 0:
            continue
        if is_hedge_symbol(symbol):
            continue   # hedge sleeve: no stop by design
        try:
            live = list_live_orders(client, symbol)
            if working_sell_stops(live) or open_non_stop_sells(live):
                continue
            plan = resolve_plan(client, symbol, p, live, persist=enabled)
            stop = plan.get("original_stop") if plan else None
            if stop is None and live:
                # resolve_plan may have nothing; leave it — we cannot invent a stop price
                pass
            if stop is None:
                continue
            price = latest_trade_price(symbol)
            if price is None:
                price = _f(getattr(p, "current_price", None))
            if price is not None and price <= stop:
                continue   # stop-fallback sell, not a restore
            entry = {"symbol": symbol, "qty": int(qty), "stop": stop,
                     "entry_key": plan.get("entry_key") if plan else None,
                     "last_price": price, "reason": "missing_stop"}
            if not enabled:
                summary["would_restore_stop"].append(entry)
                continue
            result = place_restored_stop(client, symbol, int(qty), stop, plan["entry_key"])
            entry["detail"] = result["detail"]
            entry["outcome"] = result["outcome"]
            if result["outcome"] == "restored":
                now = datetime.now(ET).isoformat()
                coid = result["client_order_id"]
                halted = 1 if summary.get("halted_day") else 0
                with sqlite3.connect(DB_PATH) as conn:
                    conn.execute("""INSERT OR IGNORE INTO exits (entry_key, attempt, client_order_id, symbol, qty, reason,
                                    trigger_price, stop_price, target, order_id, status, fill_price, time, updated_at, detail,
                                    halted_day, stop_restored, restore_order_id, restore_qty)
                                    VALUES (?, ?, ?, ?, ?, 'stop_restore', ?, ?, ?, ?, 'restored', NULL, ?, ?, ?, ?, 1, ?, ?)""",
                                 (plan["entry_key"], 0, coid, symbol, result["qty"], price, stop,
                                  plan.get("target"), result.get("order_id") or "", now, now,
                                  f"safety_net {result['detail']}", halted, result.get("order_id") or "",
                                  result["qty"]))
                    conn.commit()
                summary["stops_restored"].append(entry)
            elif result["outcome"] == "error":
                summary["errors"].append({"symbol": symbol, "detail": result["detail"]})
            # skipped (already_protected / open sell / live restore): nothing to report
        except Exception as e:
            summary["errors"].append({"symbol": symbol, "detail": f"restore_missing_stops {type(e).__name__}: {e}"})


def execute_exit(client, d, sleep=time_module.sleep):
    """Send the exit for one decision. Returns (outcome, detail). Idempotent per entry_key."""
    symbol, key = d["symbol"], d["entry_key"]
    prior = latest_exit_for(key)
    attempt = 1
    if prior:
        st = refresh_exit_order(client, prior)
        if st is None and prior["status"] == "pending" and not prior.get("order_id"):
            attempt = prior["attempt"]          # write-ahead row, broker never saw it: same id, safe to retry
        elif st in DEAD_ORDER_STATUSES:
            attempt = prior["attempt"] + 1      # earlier exit died unfilled (e.g. rejected): new attempt
        else:
            return "skipped", f"already_exited ({prior['reason']}, order {prior.get('order_id')}, status {st or prior['status']})"
    held = get_position_qty(client, symbol)
    if held <= 0:
        return "skipped", "no_long_position"
    live = list_live_orders(client, symbol)
    if open_non_stop_sells(live):
        return "skipped", "open_sell_order_exists"
    stops = working_sell_stops(live)
    if d["reason"] == "stop" and stops:
        return "skipped", "broker_stop_working (the broker stop handles this; no second sell)"
    if not is_market_open(client):
        return "skipped", "market_closed"
    # Sell-only exits go through on a 3% halted day (target, time stop, and stop fallback).
    # New buys stay blocked on /approve. The halt is recorded, not used as a gate here.
    try:
        can_trade, change = check_daily_loss_limit(client)
        halted_day = not can_trade
    except Exception:
        halted_day, change = False, 0.0
    d["halted_day"] = halted_day
    cancelled = []
    for s in stops:
        try:
            client.cancel_order_by_id(s.id)
        except Exception:
            pass
        st = wait_for_cancel(client, str(s.id), sleep=sleep)
        if st == "filled":
            _restore_stops(client, symbol, cancelled)
            return "skipped", "broker_stop_filled"
        if st not in ("canceled", "cancelled", "expired"):
            _restore_stops(client, symbol, cancelled)
            return "skipped", f"stop_cancel_unconfirmed (status {st}); stop left in place"
        cancelled.append(s)
    held = get_position_qty(client, symbol)
    if held <= 0:
        return "skipped", "position_closed_during_cancel"
    qty = int(held)
    coid = exit_client_order_id(key, attempt)
    now = datetime.now(ET).isoformat()
    halted = 1 if d.get("halted_day") else 0
    with sqlite3.connect(DB_PATH) as conn:   # write-ahead: a restart after this line reuses the same id
        conn.execute("""INSERT OR IGNORE INTO exits (entry_key, attempt, client_order_id, symbol, qty, reason,
                        trigger_price, stop_price, target, order_id, status, fill_price, time, updated_at, detail,
                        halted_day, stop_restored)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, 'pending', NULL, ?, ?, ?, ?, 0)""",
                     (key, attempt, coid, symbol, qty, d["reason"], d["last_price"], d["stop"], d["target"],
                      now, now, f"sessions_held={d['sessions_held']} plan={d['plan_source']} halted_day={bool(halted)}",
                      halted))
        conn.commit()
    try:
        order = _submit_exit_sell(client, symbol, qty, held, coid)
    except Exception as e:
        existing = None
        try:
            existing = client.get_order_by_client_id(coid)
        except Exception:
            existing = None
        if existing is not None:   # duplicate client_order_id: the broker already has this exit
            update_exit(coid, order_id=str(existing.id), status=order_status_str(existing))
            return "skipped", f"already_submitted (client_order_id {coid})"
        update_exit(coid, status="rejected", detail=f"submit failed: {e}")
        _restore_stops(client, symbol, cancelled)
        return "error", f"sell_failed_stop_restored: {e}"
    update_exit(coid, order_id=str(order.id), status=order_status_str(order) or "submitted",
                fill_price=_f(getattr(order, "filled_avg_price", None)))
    _db_exec("UPDATE position_plans SET status = 'exiting', updated_at = ? WHERE entry_key = ?", (now, key))
    log_signal("sell", symbol, "allowed",
               f"exit_check {d['reason']} sell {qty} order {order.id} trigger={d['last_price']} "
               f"stop={d['stop']} target={d['target']} sessions={d['sessions_held']} "
               f"halted_day={bool(d.get('halted_day'))}")
    enqueue_exit_followup({"client_order_id": coid, "order_id": str(order.id), "symbol": symbol,
                           "entry_key": key, "stop_price": d.get("stop"), "qty": qty,
                           "halted_day": bool(d.get("halted_day")),
                           "started_mono": time_module.monotonic(),
                           "timeout": EXIT_SELL_FOLLOWUP_SECONDS})
    return "sent", f"order {order.id} client_order_id {coid}"


def run_exit_checks(client=None, now=None, slot="manual", enabled=None, sleep=time_module.sleep):
    """Check every open long once. With enabled False: preview only, no cancels, no orders."""
    enabled = exit_checks_enabled() if enabled is None else enabled
    with STOP_RENEWAL_LOCK:   # never overlap the stop-renewal job (both touch stop orders)
        client = client or get_trading_client()
        now = now or datetime.now(ET)
        today = now.date()
        summary = {"at": now.isoformat(), "slot": slot, "enabled": enabled, "dry_run": not enabled,
                   "positions_checked": 0, "exits_sent": 0, "would_exit": [], "would_restore_stop": [],
                   "sent": [], "skipped": [], "errors": [], "stops_restored": [],
                   "halted_day": False, "daily_change_pct": None}
        try:
            can_trade, change = check_daily_loss_limit(client)
            summary["halted_day"] = not can_trade
            summary["daily_change_pct"] = round(change, 4)
        except Exception:
            pass
        if enabled:
            for row in _db_rows("SELECT * FROM exits WHERE status NOT IN ('filled','canceled','cancelled','expired','rejected','restored')"):
                refresh_exit_order(client, row)
        positions = client.get_all_positions()
        restore_missing_stops(client, positions, enabled, summary)
        held_symbols = set()
        for p in positions:
            symbol = str(p.symbol).upper()
            try:
                qty = float(p.qty)
            except Exception:
                qty = 0
            if qty <= 0:
                summary["skipped"].append({"symbol": symbol, "reason": "not_a_long_position"})
                continue
            if is_hedge_symbol(symbol):
                summary["skipped"].append({"symbol": symbol, "reason": "hedge_sleeve_exempt"})
                continue
            held_symbols.add(symbol)
            summary["positions_checked"] += 1
            try:
                live = list_live_orders(client, symbol)
                plan = resolve_plan(client, symbol, p, live, persist=enabled)
                price = latest_trade_price(symbol)
                if price is None:
                    price = _f(getattr(p, "current_price", None))
                d = evaluate_position(client, p, plan, live, today, price)
                if d["reason"] is None:
                    summary["skipped"].append({"symbol": symbol, "reason": "no_exit_applies", "last_price": price,
                                               "stop": d["stop"], "target": d["target"],
                                               "sessions_held": d["sessions_held"], "plan_source": d["plan_source"]})
                    continue
                if not enabled:
                    d["halted_day"] = summary.get("halted_day", False)
                    summary["would_exit"].append(d)
                    continue
                outcome, detail = execute_exit(client, d, sleep=sleep)
                entry = {"symbol": symbol, "reason": d["reason"], "trigger_price": price, "detail": detail,
                         "halted_day": bool(d.get("halted_day"))}
                if outcome == "sent":
                    summary["exits_sent"] += 1
                    summary["sent"].append(entry)
                elif outcome == "error":
                    summary["errors"].append(entry)
                else:
                    summary["skipped"].append(entry)
            except Exception as e:
                summary["errors"].append({"symbol": symbol, "detail": f"{type(e).__name__}: {e}"})
        if enabled:   # plans whose shares are gone (sold, stopped out) are closed, from the day after entry
            for plan in _db_rows("SELECT * FROM position_plans WHERE status IN ('open','approved','exiting')"):
                if plan["symbol"] not in held_symbols and (plan["created_at"] or "")[:10] < today.isoformat():
                    _db_exec("UPDATE position_plans SET status = 'closed', updated_at = ? WHERE entry_key = ?",
                             (now.isoformat(), plan["entry_key"]))
        EXIT_CHECK_STATE["last_result"] = summary
        EXIT_CHECK_STATE["last_run_at"] = now.isoformat()
        EXIT_CHECK_STATE["last_slot"] = slot
        print(f"EXIT_CHECK slot={slot} enabled={enabled} checked={summary['positions_checked']} "
              f"sent={summary['exits_sent']} would_exit={len(summary['would_exit'])} "
              f"would_restore_stop={len(summary['would_restore_stop'])} "
              f"stops_restored={len(summary['stops_restored'])} halted_day={summary['halted_day']} "
              f"errors={len(summary['errors'])}")
        return summary


def _as_et(value):
    if value.tzinfo is None:
        return ET.localize(value)
    return value.astimezone(ET)


def exit_schedule_for(client, day):
    """Today's two check times from Alpaca's calendar, or None on a non-trading day."""
    from alpaca.trading.requests import GetCalendarRequest
    cal = [c for c in (client.get_calendar(GetCalendarRequest(start=day, end=day)) or []) if c.date == day]
    if not cal:
        return None
    open_at, close_at = _as_et(cal[0].open), _as_et(cal[0].close)
    morning = max(ET.localize(datetime.combine(day, EXIT_MORNING_ET)),
                  open_at + timedelta(minutes=EXIT_MIN_AFTER_OPEN_MIN))
    afternoon = min(ET.localize(datetime.combine(day, EXIT_AFTERNOON_ET)),
                    close_at - timedelta(minutes=EXIT_EARLY_CLOSE_LEAD_MIN))
    last_call = close_at - timedelta(minutes=EXIT_LAST_CALL_MIN)
    return {"date": day.isoformat(), "open": open_at.isoformat(), "close": close_at.isoformat(),
            "morning": morning, "afternoon": afternoon, "last_call": last_call,
            "early_close": close_at.time() < dtime(16, 0)}


def exit_slot_done(day, slot):
    """Done = finished. A run cut short (crash, restart, Alpaca outage) is retried while its window is
    open; that is safe because every sell is deduped by its exit record and client_order_id."""
    return bool(_db_rows("SELECT 1 FROM exit_check_runs WHERE run_date = ? AND slot = ? AND finished_at IS NOT NULL",
                         (day, slot)))


def due_exit_slot(schedule, now):
    if schedule is None:
        return None
    if schedule["afternoon"] <= now <= schedule["last_call"]:
        return "afternoon"
    if schedule["morning"] <= now < schedule["afternoon"]:
        return "morning"
    return None


def exit_check_tick(now=None, client=None, sleep=time_module.sleep):
    """One scheduler step: if a check slot is due today and has not run yet, run it once."""
    now = now or datetime.now(ET)
    try:
        client = client or get_trading_client()
        process_exit_followups(client, sleep=sleep)
        cached = EXIT_CHECK_STATE.get("_schedule_cache")
        if cached and cached[0] == now.date():
            schedule = cached[1]
        else:
            schedule = exit_schedule_for(client, now.date())   # Alpaca calendar: holidays, early closes
            EXIT_CHECK_STATE["_schedule_cache"] = (now.date(), schedule)
            EXIT_CHECK_STATE["schedule_today"] = {"date": now.date().isoformat(), "trading_day": False} \
                if schedule is None else {k: (v.isoformat() if hasattr(v, "isoformat") else v)
                                          for k, v in schedule.items()}
        slot = due_exit_slot(schedule, now)
        if slot is None:
            return None
        day = now.date().isoformat()
        if exit_slot_done(day, slot):
            return None
        enabled = exit_checks_enabled()
        _db_exec("INSERT OR REPLACE INTO exit_check_runs (run_date, slot, started_at, enabled) VALUES (?, ?, ?, ?)",
                 (day, slot, now.isoformat(), 1 if enabled else 0))
        summary = run_exit_checks(client, now, slot=slot, enabled=enabled, sleep=sleep)
        _db_exec("UPDATE exit_check_runs SET finished_at = ?, summary = ? WHERE run_date = ? AND slot = ?",
                 (datetime.now(ET).isoformat(), json.dumps(summary, default=str)[:20000], day, slot))
        EXIT_CHECK_STATE["last_error"] = None
        return slot
    except Exception as e:
        EXIT_CHECK_STATE["last_error"] = f"{type(e).__name__}: {e}"
        print(f"EXIT_CHECK tick failed: {e}")
        return None


def _exit_check_loop():
    while True:
        exit_check_tick()
        try:   # hedge sleeve: apply a target stored outside regular hours (no-op unless pending)
            import hedge as _hedge
            _hedge.pending_tick()
        except Exception as e:
            print(f"HEDGE pending tick failed: {type(e).__name__}")
        time_module.sleep(EXIT_LOOP_SECONDS)


def start_exit_check_thread():
    if EXIT_CHECK_STATE["thread_started"]:
        start_exit_followup_thread()
        return None
    t = threading.Thread(target=_exit_check_loop, name="exit-checks", daemon=True)
    t.start()
    EXIT_CHECK_STATE["thread_started"] = True
    start_exit_followup_thread()
    return t


def recent_exits(limit=20):
    try:
        return _db_rows("SELECT * FROM exits ORDER BY id DESC LIMIT ?", (limit,))
    except Exception:
        return []


def exit_checks_summary():
    last = EXIT_CHECK_STATE["last_result"] or {}
    return {"enabled": exit_checks_enabled(), "thread_started": EXIT_CHECK_STATE["thread_started"],
            "last_run_at": EXIT_CHECK_STATE["last_run_at"], "last_slot": EXIT_CHECK_STATE["last_slot"],
            "exits_sent_last_run": last.get("exits_sent"), "would_exit_last_run": len(last.get("would_exit") or []),
            "would_restore_stop_last_run": len(last.get("would_restore_stop") or []),
            "stops_restored_last_run": len(last.get("stops_restored") or []),
            "halted_day_last_run": last.get("halted_day"),
            "last_error": EXIT_CHECK_STATE["last_error"]}
# === EXIT CHECKS (END) ===


def _autonomy_status_block():
    try:
        import autonomy as _autonomy
        _autonomy.init_autonomy_db()
        return _autonomy.status_block()
    except Exception as e:
        enabled = os.getenv("AUTONOMY_MODE", "false").strip().lower() in ("true", "1", "yes", "on")
        return {"enabled": enabled, "error": type(e).__name__}


def _hedge_status_block(account=None, positions=None):
    try:
        import hedge as _hedge
        return _hedge.status_block(account=account, positions=positions)
    except Exception as e:
        return {"error": type(e).__name__}


@app.on_event("startup")
def startup():
    init_db()
    init_stop_renewal_db()
    start_stop_renewal_thread()
    init_exit_checks_db()
    try:
        import hedge as _hedge
        _hedge.init_hedge_db()
    except Exception as e:
        print(f"LOG_ERROR hedge init: {type(e).__name__}")
    start_exit_check_thread()
    try:
        import autonomy as _autonomy
        _autonomy.init_autonomy_db()
        _autonomy.on_startup()
    except Exception as e:
        print(f"LOG_ERROR autonomy startup: {type(e).__name__}")

@app.get("/")
def root():
    return {"status": "ok", "agent": "200", "mode": "paper"}

@app.get("/health")
def health():
    return {"status": "ok"}

@app.get("/status")
def status():
    try:
        client = get_trading_client()
        account = client.get_account()
        positions = client.get_all_positions()
        return {
            "equity": float(account.equity),
            "buying_power": float(account.buying_power),
            "open_positions": len(positions),
            "trades_today": count_entry_trades_today(client),
            "watchlist": sorted(WATCHLIST),  # display only
            "regime": shadow_regime(),
            "industry": {name: industry_note(name) for name in sorted(WATCHLIST)},
            "shorts_enabled": SHORTS_ENABLED,
            "max_positions": MAX_POSITIONS,
            "version": deployed_version(),
            "exit_checks": exit_checks_summary(),
            "autonomy": _autonomy_status_block(),
            "hedge": _hedge_status_block(account, positions),
        }
    except Exception as e:
        body = {"status": "error", "message": str(e), "version": deployed_version()}
        try:
            body["autonomy"] = _autonomy_status_block()
        except Exception:
            pass
        return body

@app.get("/signals")
def signals():
    return {"signals": SIGNAL_LOG[-50:]}

@app.get("/signals/persistent")
def signals_persistent(limit: int = 50):
    return {"signals": get_recent_signals(limit)}

@app.get("/summary/today")
def summary_today():
    return end_of_day_summary()

@app.get("/positions")
def positions():
    try:
        client = get_trading_client()
        pos_list = client.get_all_positions()
        out = []
        for p in pos_list:
            stop_price = None
            try:
                open_orders = client.get_orders(GetOrdersRequest(status=QueryOrderStatus.OPEN, symbols=[p.symbol]))
                for o in open_orders:
                    if "stop" in str(getattr(o, "order_type", "")).lower():
                        stop_price = float(getattr(o, "stop_price", 0) or 0) or None
                        break
            except Exception:
                pass
            out.append({
                "symbol": p.symbol,
                "qty": float(p.qty),
                "side": "long" if float(p.qty) > 0 else "short",
                "avg_entry_price": float(p.avg_entry_price),
                "current_price": float(p.current_price) if p.current_price else None,
                "unrealized_pl": float(p.unrealized_pl) if p.unrealized_pl else None,
                "stop_price": stop_price,
                "hedge": is_hedge_symbol(p.symbol),
            })
        return {"positions": out}
    except Exception as e:
        return {"status": "error", "message": str(e)}

@app.post("/memo")
async def memo(request: Request):
    data = await request.json()
    ticker = normalize_ticker(data.get("ticker", ""))
    if not ticker:
        return {"status": "ignored", "reason": "ticker_required"}
    signal_row = get_latest_signal_for(ticker)
    if not signal_row:
        return {"status": "no_signal", "ticker": ticker}
    memo_result = await generate_memo(ticker, signal_row)
    return {"status": "ok", "memo": memo_result}

@app.post("/approve")
async def approve(request: Request):
    data = await request.json()
    action = (data.get("action") or "").lower().strip()
    ticker = normalize_ticker(data.get("ticker", ""))
    stop_raw = data.get("stop")

    if action not in ("buy", "sell", "short", "cover"):
        log_signal(action, ticker, "blocked", "approve: action must be buy, sell, short, or cover")
        return {"status": "ignored", "reason": "bad_action", "message": "action must be buy, sell, short, or cover"}
    if not ticker:
        log_signal(action, ticker, "blocked", "approve: ticker required")
        return {"status": "error", "reason": "ticker_required", "message": "ticker required"}

    # Autonomy mode: Rook's /approve posts are suggestions, not live orders.
    # Flag off: this branch is skipped and /approve behaves exactly as before.
    try:
        import autonomy as _autonomy
        autonomy_on = _autonomy.autonomy_mode_enabled()
    except Exception:
        autonomy_on = os.getenv("AUTONOMY_MODE", "false").strip().lower() in ("true", "1", "yes", "on")
        _autonomy = None
    if autonomy_on:
        if _autonomy is None:
            log_signal(action, ticker, "blocked", "approve: autonomy module unavailable; no order placed")
            return {"status": "error", "reason": "suggestion_store_failed",
                    "message": "autonomy mode is on but the suggestion could not be stored; no order was placed"}
        return _autonomy.store_approve_suggestion(data, action, ticker, stop_raw)

    client = get_trading_client()

    if not is_market_open(client):
        log_signal(action, ticker, "blocked", "approve: market_closed")
        return {"status": "ignored", "reason": "market_closed", "message": "Market is closed"}

    try:
        can_trade, daily_change = check_daily_loss_limit(client)
        halted_day = not can_trade
        # On a 3% halted day, a SELL that closes or reduces an existing long is allowed
        # (Rook's 2 PM routine posts those through /approve until EXIT_CHECKS_ENABLED is on).
        # New buys, shorts, and covers stay blocked, exactly as before.
        if halted_day and action != "sell":
            reason = f"approve: daily loss limit {daily_change:.2f}%"
            log_signal(action, ticker, "blocked", reason)
            return {"status": "halted", "reason": "daily_loss_limit", "message": reason}

        # Entries (buy/short) count toward daily limit; exits do not
        if action in ("buy", "short"):
            entries_today = count_entry_trades_today(client)
            if entries_today >= MAX_TRADES_PER_DAY:
                log_signal(action, ticker, "blocked", f"approve: max trades per day ({MAX_TRADES_PER_DAY})")
                return {"status": "ignored", "reason": "max_trades", "message": f"Max trades per day ({MAX_TRADES_PER_DAY}) reached"}

        if has_pending_order(client, ticker):
            log_signal(action, ticker, "blocked", "approve: pending order exists")
            return {"status": "ignored", "reason": "pending_order", "message": f"Pending order exists for {ticker}"}

        account = client.get_account()
        equity = float(account.equity)
        pending_reduce = None

        # ---------- BUY ----------
        if action == "buy":
            if is_hedge_symbol(ticker):
                # The hedge ticker is managed only by POST /hedge (its own sizing, no stop).
                log_signal(action, ticker, "blocked", "approve: hedge ticker is managed by /hedge")
                return JSONResponse(status_code=409, content={
                    "status": "refused", "reason": "hedge_ticker_reserved", "ticker": ticker,
                    "message": f"{ticker} is the hedge sleeve ticker; set its weight with POST /hedge"})
            # Regime veto: a RISK-OFF reading refuses new long buys (exits are handled below, unaffected).
            regime_reading = shadow_regime()
            if regime_reading.get("veto") is True:
                return regime_veto_refusal(action, ticker, regime_reading)
            if regime_reading.get("risk_on") not in ("yes", "no"):
                print(
                    f"REGIME_UNAVAILABLE ticker={ticker} action=buy "
                    f"regime={regime_reading.get('regime')} note={regime_reading.get('note')} "
                    f"-> veto not applied (fail-open), buy continues to the normal checks"
                )
            current_qty = get_position_qty(client, ticker)
            if current_qty > 0:
                log_signal(action, ticker, "blocked", "approve: already long")
                return {"status": "ignored", "reason": "already_long", "message": f"Already long {ticker}"}
            if sold_ticker_today(client, ticker):
                log_signal(action, ticker, "blocked", "approve: already sold today")
                return {"status": "ignored", "reason": "sold_today", "message": f"Already sold {ticker} today"}
            open_count = get_open_positions_count(client)
            if open_count >= MAX_POSITIONS:
                log_signal(action, ticker, "blocked", f"approve: max positions ({MAX_POSITIONS})")
                return {"status": "ignored", "reason": "max_positions", "message": f"Max positions ({MAX_POSITIONS}) reached"}

            # Sizing: every buy must carry a valid protective stop. There is no unprotected
            # fixed-size fallback any more; a missing or invalid stop is rejected with a 422.
            stop, stop_error = parse_stop_value(stop_raw)
            if stop_error:
                return bad_stop_rejection(action, ticker, stop_raw, *stop_error)
            # Need a reference entry; use last trade price or reject if missing
            # For simplicity we require the caller to have a reasonable stop relative to current price.
            # We fetch a quote if possible; fall back to rejecting if we cannot size.
            entry = None
            try:
                # Use latest trade via data client if available; otherwise require stop only and use account last price proxy
                from alpaca.data.historical import StockHistoricalDataClient
                from alpaca.data.requests import StockLatestTradeRequest
                data_client = StockHistoricalDataClient(get_alpaca_key(), get_alpaca_secret())
                trade = data_client.get_stock_latest_trade(StockLatestTradeRequest(symbol_or_symbols=ticker))
                entry = float(trade[ticker].price)
            except Exception:
                entry = None
            if entry is None:
                return {"status": "ignored", "reason": "no_price", "message": "Could not determine entry price for sizing"}
            if stop >= entry:
                return bad_stop_rejection(
                    action, ticker, stop_raw, "bad_stop",
                    f"stop {stop} must be below the current price {entry} for a long", entry=entry,
                )
            if (entry - stop) / entry < MIN_STOP_PCT:
                return bad_stop_rejection(
                    action, ticker, stop_raw, "bad_stop",
                    f"stop must be at least {MIN_STOP_PCT*100:.1f}% below entry", entry=entry,
                )
            # Hedge carve-out: size (1% risk and 25% cap) against equity left after the hedge target.
            # With no hedge target set this equals account equity, i.e. unchanged behavior.
            qty = compute_qty(hedge_sizing_equity(equity), entry, stop, RISK_PCT)
            if qty <= 0:
                return {"status": "ignored", "reason": "size_zero", "message": "computed quantity is 0"}

            side = OrderSide.BUY
            # OTO entry with a GTC protective stop (always present for buys now)
            order_data = MarketOrderRequest(
                symbol=ticker,
                qty=qty,
                side=side,
                time_in_force=TimeInForce.GTC,
                order_class=OrderClass.OTO,
                stop_loss=StopLossRequest(stop_price=round(stop, 2)),
            )

        # ---------- SHORT ----------
        elif action == "short":
            if not SHORTS_ENABLED:
                return {"status": "ignored", "reason": "shorts_disabled", "message": "SHORTS_ENABLED is false"}
            if qqq_above_sma50():
                log_signal(action, ticker, "blocked", "regime_blocks_short")
                return {"status": "ignored", "reason": "regime_blocks_short", "message": "QQQ above 50-day SMA; shorts blocked"}
            if not is_shortable(client, ticker):
                return {"status": "ignored", "reason": "not_shortable", "message": f"{ticker} is not shortable / easy to borrow"}
            current_qty = get_position_qty(client, ticker)
            if current_qty < 0:
                return {"status": "ignored", "reason": "already_short", "message": f"Already short {ticker}"}
            open_count = get_open_positions_count(client)
            if open_count >= MAX_POSITIONS:
                return {"status": "ignored", "reason": "max_positions", "message": f"Max positions ({MAX_POSITIONS}) reached"}

            if stop_raw is None:
                return {"status": "ignored", "reason": "bad_stop", "message": "short requires a stop above entry"}
            try:
                stop = float(stop_raw)
            except Exception:
                return {"status": "ignored", "reason": "bad_stop", "message": "stop must be a number"}

            entry = None
            try:
                from alpaca.data.historical import StockHistoricalDataClient
                from alpaca.data.requests import StockLatestTradeRequest
                data_client = StockHistoricalDataClient(get_alpaca_key(), get_alpaca_secret())
                trade = data_client.get_stock_latest_trade(StockLatestTradeRequest(symbol_or_symbols=ticker))
                entry = float(trade[ticker].price)
            except Exception:
                entry = None
            if entry is None:
                return {"status": "ignored", "reason": "no_price", "message": "Could not determine entry price for sizing"}
            if stop <= entry:
                return {"status": "ignored", "reason": "bad_stop", "message": "stop must be above entry for a short"}
            if (stop - entry) / entry < MIN_STOP_PCT:
                return {"status": "ignored", "reason": "bad_stop", "message": f"stop must be at least {MIN_STOP_PCT*100:.1f}% above entry"}

            qty = compute_qty(equity, entry, stop, SHORT_RISK_PCT)
            if qty <= 0:
                return {"status": "ignored", "reason": "size_zero", "message": "computed quantity is 0"}

            side = OrderSide.SELL
            order_data = MarketOrderRequest(
                symbol=ticker,
                qty=qty,
                side=side,
                time_in_force=TimeInForce.GTC,
                order_class=OrderClass.OTO,
                stop_loss=StopLossRequest(stop_price=round(stop, 2)),
            )

        # ---------- SELL (close long) ----------
        elif action == "sell":
            current_qty = get_position_qty(client, ticker)
            if current_qty <= 0:
                return {"status": "ignored", "reason": "no_position", "message": f"No long position in {ticker}"}
            held = int(abs(current_qty))
            requested, qty_error = parse_optional_sell_qty(data.get("qty"))
            if qty_error:
                log_signal(action, ticker, "blocked", f"approve: {qty_error[0]} ({qty_error[1]})")
                return {"status": "ignored", "reason": qty_error[0], "message": qty_error[1]}
            if requested is not None and requested > held:
                msg = f"sell qty {requested} exceeds the {held} shares held in {ticker}"
                log_signal(action, ticker, "blocked", f"approve: qty_exceeds_position ({msg})")
                return {"status": "ignored", "reason": "qty_exceeds_position", "message": msg}
            qty = requested if requested is not None else held
            # Same as a normal /approve sell: cancel the working GTC stop(s) first so the
            # market sell is not a second sell on the same shares, then sell.
            cancelled_stops = cancel_open_stops(client, ticker) or []
            side = OrderSide.SELL
            sell_coid = reducing_sell_client_order_id(ticker)
            order_data = MarketOrderRequest(
                symbol=ticker,
                qty=qty,
                side=side,
                time_in_force=TimeInForce.DAY,
                client_order_id=sell_coid,
            )
            pending_reduce = {
                "held": held, "cancelled": cancelled_stops, "client_order_id": sell_coid, "qty": qty,
            }

        # ---------- COVER (close short) ----------
        elif action == "cover":
            current_qty = get_position_qty(client, ticker)
            if current_qty >= 0:
                return {"status": "ignored", "reason": "no_position", "message": f"No short position in {ticker}"}
            cancel_open_stops(client, ticker)
            qty = int(abs(current_qty))
            side = OrderSide.BUY
            order_data = MarketOrderRequest(
                symbol=ticker,
                qty=qty,
                side=side,
                time_in_force=TimeInForce.DAY,
            )

        else:
            return {"status": "ignored", "reason": "bad_action"}

        # Submit
        order = client.submit_order(order_data)
        if action == "buy":
            # Remember entry, ORIGINAL stop and 2R target for the exit checks. Never raises.
            record_entry_plan(ticker, order.id, entry, stop)
        if action == "sell" and pending_reduce is not None:
            try:
                stop_price = None
                for o in pending_reduce.get("cancelled") or []:
                    sp = _f(getattr(o, "stop_price", None))
                    if sp:
                        stop_price = sp
                        break
                plan = None
                try:
                    plan = open_plan_for(ticker)
                except Exception:
                    plan = None
                if stop_price is None and plan:
                    stop_price = plan.get("original_stop")
                if stop_price is not None:
                    enqueue_reducing_sell_followup(
                        client_order_id=pending_reduce["client_order_id"],
                        order_id=str(getattr(order, "id", "") or ""),
                        symbol=ticker,
                        stop_price=stop_price,
                        entry_key=(plan or {}).get("entry_key") or f"approve:{ticker}",
                        held_before=pending_reduce.get("held"),
                        sell_qty=pending_reduce.get("qty"),
                    )
            except Exception as e:
                print(f"LOG_ERROR reducing-sell follow-up enqueue failed: {type(e).__name__}")
        try:
            import autonomy as _autonomy
            _autonomy.init_autonomy_db()
            _autonomy.record_trade_event(
                "rules", "approve", action, ticker, qty,
                price=None, stop=stop if action in ("buy", "short") else None,
                order_id=str(getattr(order, "id", "") or ""),
                client_order_id=getattr(order_data, "client_order_id", None),
            )
        except Exception as e:
            print(f"LOG_ERROR record_trade_event failed: {type(e).__name__}")
        detail = f"approve paper {action} {qty} order {order.id}"
        extra = None
        if halted_day:
            detail += " halted_day=True"
            extra = {"halted_day": True}
        log_row = log_signal(action, ticker, "allowed", detail, extra=extra)
        resp = {
            "status": "success",
            "message": f"Approved paper trade placed: {action} {qty} {ticker}",
            "order_id": str(order.id),
            "qty": qty,
        }
        if halted_day:
            resp["halted_day"] = True
        if log_row.get("log_error"):
            resp["log_error"] = True
        return resp

    except Exception as e:
        log_signal(action, ticker, "blocked", f"approve order failed {type(e).__name__}")
        return {"status": "error", "message": str(e)}

@app.get("/regime")
def regime():
    return shadow_regime()

@app.get("/industry")
def industry():
    return {
        "feed": INDUSTRY_FEED,
        "map": {name: industry_note(name) for name in sorted(WATCHLIST)},
    }

@app.get("/stops/renewal")
def stops_renewal():
    """Read-only: what the daily GTC stop renewal did last, and any stop still waiting to be re-placed."""
    return {
        "renew_after_days": STOP_RENEW_AFTER_DAYS,
        "renew_within_days_of_expiry": STOP_RENEW_WITHIN_DAYS,
        "schedule_et": f"weekdays from {STOP_RENEWAL_START_ET.strftime('%H:%M')} (catch-up until {STOP_RENEWAL_LATEST_ET.strftime('%H:%M')})",
        "thread_started": STOP_RENEWAL_STATE["thread_started"],
        "last_run_at": STOP_RENEWAL_STATE["last_run_at"],
        "last_result": STOP_RENEWAL_STATE["last_result"],
        "last_error": STOP_RENEWAL_STATE["last_error"],
        "pending_repairs": pending_stop_repairs(),
        "recent": recent_stop_renewals(20),
    }

@app.get("/exits/status")
def exits_status(limit: int = 20):
    """Read-only: the in-app exit checks (stop / 2R target / 10-day time stop). Places nothing."""
    out = exit_checks_summary()
    out.update({
        "flag": "EXIT_CHECKS_ENABLED (default off; off = preview only, no orders)",
        "rules": {"stop": "last price <= stop and no broker stop working",
                  "target_2R": f"last price >= entry + {EXIT_TARGET_R:g} x (entry - original stop)",
                  "time_stop": f"{EXIT_TIME_STOP_SESSIONS} full trading sessions held after the entry day",
                  "halted_day": "3% daily-loss halt does not block these sell-only exits; new buys stay blocked on /approve",
                  "late_reject": "an accepted exit sell that is later rejected, canceled or expired gets its GTC stop restored at the original stop for remaining qty"},
        "schedule_et": (f"trading days at {EXIT_MORNING_ET.strftime('%H:%M')} and {EXIT_AFTERNOON_ET.strftime('%H:%M')} "
                        f"(early close: {EXIT_EARLY_CLOSE_LEAD_MIN} min before the close)"),
        "schedule_today": EXIT_CHECK_STATE["schedule_today"],
        "last_result": EXIT_CHECK_STATE["last_result"],
        "recent_exits": recent_exits(max(1, min(int(limit), 200))),
        "open_plans": _safe_open_plans(),
    })
    return out

def _safe_open_plans():
    try:
        return _db_rows("SELECT * FROM position_plans WHERE status IN ('open','approved','exiting') ORDER BY created_at")
    except Exception:
        return []

@app.post("/webhook")
async def webhook(request: Request):
    """Legacy TradingView path. Watchlist still applies here."""
    data = await request.json()
    action = (data.get("action") or "").lower().strip()
    ticker = normalize_ticker(data.get("ticker", ""))
    if not on_watchlist(ticker):
        log_signal(action, ticker, "blocked", "not_on_watchlist")
        return {"status": "ignored", "reason": "not_on_watchlist", "ticker": ticker}
    # Forward to approve logic by constructing a minimal request body
    # (re-use the same client path for consistency)
    # For simplicity, re-call the core checks by building a fake request is hard;
    # we implement a thin wrapper that posts internally via the same rules.
    # Direct call of the approve handler logic is duplicated lightly here for compatibility.
    return await approve(request)


# Autonomy endpoints (/autonomy/*, GET /compare). Inert until AUTONOMY_MODE is on.
import autonomy as autonomy_mod
autonomy_mod.mount(app)

# Hedge sleeve endpoints (POST /hedge, GET /hedge).
import hedge as hedge_mod
hedge_mod.mount(app)
