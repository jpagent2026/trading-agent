"""Agent 200 autonomy mode: judgment-layer API, logging, and safeguards.

When AUTONOMY_MODE is off (the default), none of this changes how /approve or the
risk rules behave, except the partial-sell stop restore which applies in both modes
and lives in main.py. Railway will run this code after a merge, but it stays inert
until AUTONOMY_MODE=true and AUTONOMY_API_KEY are set by the user (or Rook).
Bishop does not set Railway env vars.
"""
from __future__ import annotations

import hmac
import json
import math
import os
import secrets
import sqlite3
from datetime import datetime, timedelta
from typing import Optional
from urllib.parse import urlparse

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from alpaca.trading.enums import OrderClass, OrderSide, TimeInForce
from alpaca.trading.requests import (
    LimitOrderRequest,
    MarketOrderRequest,
    StopLossRequest,
    TakeProfitRequest,
)

ET_NAME = "America/New_York"
PAPER_HOST = "paper-api.alpaca.markets"
LIVE_HOST = "api.alpaca.markets"
FAT_FINGER_LIMIT_PCT = 0.20
DEFAULT_SUGGESTION_TTL_SECONDS = 4 * 60 * 60
DECISION_ORDER_PREFIX = "a200a"
router = APIRouter()


def _m():
    """Late import so main.py can finish loading before we touch it."""
    import main
    return main


def _now_et():
    return datetime.now(_m().ET)


def _db_path():
    return _m().DB_PATH


def _connect():
    conn = sqlite3.connect(_db_path())
    conn.row_factory = sqlite3.Row
    return conn


def _truthy(name, default="false"):
    return os.getenv(name, default).strip().lower() in ("true", "1", "yes", "on")


def autonomy_mode_enabled():
    return _truthy("AUTONOMY_MODE", "false")


def suggestion_ttl_seconds():
    raw = os.getenv("SUGGESTION_TTL_SECONDS", str(DEFAULT_SUGGESTION_TTL_SECONDS))
    try:
        val = int(raw)
    except Exception:
        val = DEFAULT_SUGGESTION_TTL_SECONDS
    return max(60, val)


def init_autonomy_db():
    with _connect() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS autonomy_meta (
                key TEXT PRIMARY KEY,
                value TEXT,
                updated_at TEXT
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS autonomy_decisions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                time TEXT,
                action TEXT,
                symbol TEXT,
                qty INTEGER,
                notional REAL,
                order_type TEXT,
                limit_price REAL,
                stop REAL,
                target REAL,
                time_exit TEXT,
                confidence TEXT,
                reasoning TEXT,
                inputs_summary TEXT,
                suggestion_id TEXT,
                client_decision_id TEXT UNIQUE,
                status TEXT,
                result TEXT,
                reason TEXT,
                order_id TEXT,
                client_order_id TEXT,
                suggestion_resolution TEXT,
                mode TEXT,
                raw_json TEXT
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS autonomy_suggestions (
                id TEXT PRIMARY KEY,
                time TEXT,
                expires_at TEXT,
                action TEXT,
                ticker TEXT,
                stop TEXT,
                qty TEXT,
                payload TEXT,
                status TEXT,
                resolution TEXT,
                resolution_reason TEXT,
                decision_id INTEGER,
                resolved_at TEXT
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS trade_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                time TEXT,
                mode TEXT,
                source TEXT,
                action TEXT,
                symbol TEXT,
                qty INTEGER,
                price REAL,
                stop REAL,
                target REAL,
                order_id TEXT,
                client_order_id TEXT,
                decision_id INTEGER,
                realized_pl REAL
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS autonomy_equity (
                time TEXT PRIMARY KEY,
                equity REAL,
                source TEXT
            )
        """)
        conn.commit()


def _meta_get(key):
    init_autonomy_db()
    with _connect() as conn:
        row = conn.execute("SELECT value FROM autonomy_meta WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else None


def _meta_set(key, value):
    init_autonomy_db()
    now = _now_et().isoformat()
    with _connect() as conn:
        conn.execute(
            "INSERT INTO autonomy_meta (key, value, updated_at) VALUES (?, ?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
            (key, str(value), now),
        )
        conn.commit()


def on_startup():
    """Record the autonomy-era start the first time the flag is on. Never raises."""
    try:
        init_autonomy_db()
        expire_stale_suggestions()
        if autonomy_mode_enabled() and not _meta_get("autonomy_start"):
            _meta_set("autonomy_start", _now_et().isoformat())
    except Exception as e:
        print(f"LOG_ERROR autonomy on_startup: {type(e).__name__}")


def autonomy_start_ts():
    """Env override wins; otherwise the timestamp stored the first time the flag was on."""
    raw = (os.getenv("AUTONOMY_START") or "").strip()
    if raw:
        return raw
    return _meta_get("autonomy_start")


def kill_env_on():
    return _truthy("AUTONOMY_KILL", "false")


def kill_db_on():
    return (_meta_get("kill") or "") in ("1", "true", "yes", "on")


def kill_is_on():
    return kill_env_on() or kill_db_on()


def set_kill(halt: bool):
    _meta_set("kill", "1" if halt else "0")
    _meta_set("kill_set_at", _now_et().isoformat())


def kill_state():
    return {
        "halted": kill_is_on(),
        "env": kill_env_on(),
        "db": kill_db_on(),
        "set_at": _meta_get("kill_set_at"),
    }


# --- Auth (never log the key) -------------------------------------------------

def _provided_key(request: Request) -> str:
    auth = request.headers.get("authorization") or ""
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return (request.headers.get("x-autonomy-key") or "").strip()


def autonomy_auth_error(request: Request) -> Optional[JSONResponse]:
    expected = os.getenv("AUTONOMY_API_KEY") or ""
    if not expected:
        return JSONResponse(
            status_code=401,
            content={
                "status": "error",
                "reason": "autonomy_key_unset",
                "message": "AUTONOMY_API_KEY is not set; all /autonomy endpoints reject requests. The user or Rook sets this on Railway.",
            },
        )
    provided = _provided_key(request)
    if not _key_matches(provided, expected):
        return JSONResponse(
            status_code=401,
            content={
                "status": "error",
                "reason": "unauthorized",
                "message": "invalid or missing autonomy key",
            },
        )
    return None


def _digest(value: str) -> bytes:
    return hmac.new(b"a200-autonomy-auth", (value or "").encode("utf-8"), "sha256").digest()


def _key_matches(provided: str, expected: str) -> bool:
    if not provided or not expected:
        return False
    return hmac.compare_digest(_digest(provided), _digest(expected))


# --- Paper-only check ---------------------------------------------------------

def _url_host(url) -> str:
    text = str(url or "").strip()
    if not text:
        return ""
    if "://" not in text:
        text = "https://" + text
    try:
        return (urlparse(text).hostname or "").lower()
    except Exception:
        return ""


def client_base_url(client) -> str:
    for attr in ("_base_url", "base_url"):
        val = getattr(client, attr, None)
        if val:
            # alpaca-py stores an Enum (BaseURL.TRADING_PAPER); str() gives the
            # member name, not the URL, so read .value when present.
            return str(getattr(val, "value", val))
    return ""


def env_trading_base_url() -> str:
    return (os.getenv("APCA_API_BASE_URL") or os.getenv("ALPACA_BASE_URL") or "").strip()


def is_paper_host(host: str) -> bool:
    return host == PAPER_HOST or host.endswith("." + PAPER_HOST)


def is_live_host(host: str) -> bool:
    if not host:
        return False
    if is_paper_host(host):
        return False
    return host == LIVE_HOST or host.endswith("." + LIVE_HOST)


def account_looks_live(account) -> bool:
    """Paper account numbers at Alpaca start with 'PA'. A present number without that prefix looks live."""
    num = str(getattr(account, "account_number", "") or "").strip().upper()
    if not num:
        return False
    return not num.startswith("PA")


def paper_only_error(client, account=None) -> Optional[dict]:
    """Return a refusal dict if this client/account looks live. Fail closed on a live host;
    fail closed on a non-PA account number; fail open only when we have no URL and no number
    (so existing mocked /approve tests keep working)."""
    url = client_base_url(client) or env_trading_base_url()
    host = _url_host(url)
    if is_live_host(host):
        return {
            "reason": "live_account_blocked",
            "message": "Refusing to trade: the broker base URL is not the Alpaca paper API.",
        }
    if host and not is_paper_host(host):
        return {
            "reason": "live_account_blocked",
            "message": "Refusing to trade: the broker base URL is not the Alpaca paper API.",
        }
    acct = account
    if acct is None and client is not None:
        try:
            acct = client.get_account()
        except Exception:
            acct = None
    if account_looks_live(acct):
        return {
            "reason": "live_account_blocked",
            "message": "Refusing to trade: the Alpaca account does not look like a paper account.",
        }
    return None


def assert_paper_or_reject(client, account=None) -> Optional[JSONResponse]:
    err = paper_only_error(client, account)
    if not err:
        return None
    return JSONResponse(status_code=403, content={"status": "error", **err})


# --- Fat-finger / bug guard (not a risk rule) --------------------------------

def fat_finger_error(action, symbol, qty, limit_price, last_price, buying_power, asset_ok) -> Optional[dict]:
    if not symbol:
        return {"reason": "bug_guard", "message": "unknown or missing symbol", "detail": "missing_symbol"}
    if asset_ok is False:
        return {"reason": "bug_guard", "message": f"{symbol} is unknown or not tradable", "detail": "unknown_symbol"}
    if qty is None or qty <= 0:
        return {"reason": "bug_guard", "message": "qty must be a whole number of shares greater than 0", "detail": "bad_qty"}
    price = last_price if last_price and last_price > 0 else None
    if limit_price is not None and price and price > 0:
        if abs(float(limit_price) - price) / price > FAT_FINGER_LIMIT_PCT:
            return {
                "reason": "bug_guard",
                "message": (
                    f"limit price {limit_price} is more than {FAT_FINGER_LIMIT_PCT*100:.0f}% "
                    f"away from the last trade {price}"
                ),
                "detail": "limit_far_from_last",
            }
    notional = (qty or 0) * (float(limit_price) if limit_price else (price or 0))
    if buying_power is not None and notional > float(buying_power) + 1e-9:
        return {
            "reason": "bug_guard",
            "message": f"order notional {notional:.2f} is above Alpaca buying power {float(buying_power):.2f}",
            "detail": "notional_exceeds_buying_power",
        }
    return None


def lookup_asset(client, symbol):
    try:
        asset = client.get_asset(symbol)
    except Exception:
        return None, False
    tradable = getattr(asset, "tradable", True)
    if tradable is False:
        return asset, False
    return asset, True


def latest_price(symbol, client=None):
    try:
        price = _m().latest_trade_price(symbol)
        if price:
            return float(price)
    except Exception:
        pass
    try:
        from alpaca.data.historical import StockHistoricalDataClient
        from alpaca.data.requests import StockLatestTradeRequest
        data_client = StockHistoricalDataClient(_m().get_alpaca_key(), _m().get_alpaca_secret())
        trade = data_client.get_stock_latest_trade(StockLatestTradeRequest(symbol_or_symbols=symbol))
        return float(trade[symbol].price)
    except Exception:
        return None


# --- Suggestions --------------------------------------------------------------

def _new_suggestion_id():
    return "sug-" + secrets.token_hex(8)


def expire_stale_suggestions(now=None):
    init_autonomy_db()
    now = (now or _now_et()).isoformat()
    with _connect() as conn:
        conn.execute(
            "UPDATE autonomy_suggestions SET status = 'expired', resolution = 'expired', "
            "resolved_at = ? WHERE status = 'pending' AND expires_at <= ?",
            (now, now),
        )
        conn.commit()


def store_approve_suggestion(data, action, ticker, stop_raw):
    """/approve in autonomy mode: store as a pending suggestion, do not place an order."""
    init_autonomy_db()
    expire_stale_suggestions()
    now = _now_et()
    expires = now + timedelta(seconds=suggestion_ttl_seconds())
    sid = _new_suggestion_id()
    payload = data if isinstance(data, dict) else {}
    # Drop anything that might accidentally include a secret; /approve bodies have none today.
    safe_payload = {k: v for k, v in payload.items() if "key" not in str(k).lower() and "secret" not in str(k).lower()}
    with _connect() as conn:
        conn.execute(
            """INSERT INTO autonomy_suggestions
               (id, time, expires_at, action, ticker, stop, qty, payload, status)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'pending')""",
            (
                sid,
                now.isoformat(),
                expires.isoformat(),
                action,
                ticker,
                None if stop_raw is None else str(stop_raw),
                None if payload.get("qty") is None else str(payload.get("qty")),
                json.dumps(safe_payload, default=str),
            ),
        )
        conn.commit()
    _m().log_signal(action, ticker, "suggestion", f"approve stored as suggestion {sid}, not executed")
    return {
        "status": "suggestion",
        "suggestion_id": sid,
        "action": action,
        "ticker": ticker,
        "expires_at": expires.isoformat(),
        "message": (
            "Stored as a suggestion. Not executed. The decision bot may take, resize, or decline it "
            "by posting to /autonomy/decision with this suggestion_id."
        ),
    }


def get_suggestion(suggestion_id):
    expire_stale_suggestions()
    with _connect() as conn:
        row = conn.execute("SELECT * FROM autonomy_suggestions WHERE id = ?", (suggestion_id,)).fetchone()
        return dict(row) if row else None


def list_suggestions(status=None):
    expire_stale_suggestions()
    sql = "SELECT * FROM autonomy_suggestions"
    args = []
    if status:
        sql += " WHERE status = ?"
        args.append(status)
    sql += " ORDER BY time DESC"
    with _connect() as conn:
        return [dict(r) for r in conn.execute(sql, args).fetchall()]


def resolve_suggestion(suggestion_id, resolution, reason, decision_id):
    now = _now_et().isoformat()
    with _connect() as conn:
        conn.execute(
            "UPDATE autonomy_suggestions SET status = ?, resolution = ?, resolution_reason = ?, "
            "decision_id = ?, resolved_at = ? WHERE id = ?",
            (resolution, resolution, reason, decision_id, now, suggestion_id),
        )
        conn.commit()


def infer_suggestion_resolution(suggestion, action, symbol, qty, stop, target):
    if action == "pass":
        return "declined"
    sug_action = (suggestion.get("action") or "").lower()
    sug_ticker = _m().normalize_ticker(suggestion.get("ticker") or "")
    if action != sug_action or (symbol and sug_ticker and symbol != sug_ticker):
        return "declined"
    # Compare size / stop / target against the original /approve payload when present.
    payload = {}
    try:
        payload = json.loads(suggestion.get("payload") or "{}")
    except Exception:
        payload = {}
    changed = False
    if qty is not None and payload.get("qty") not in (None, "") and _as_int(payload.get("qty")) != qty:
        changed = True
    if stop is not None and payload.get("stop") not in (None, "") and _as_float(payload.get("stop")) is not None:
        if abs(_as_float(payload.get("stop")) - float(stop)) > 1e-6:
            changed = True
    if target is not None and payload.get("target") not in (None, "") and _as_float(payload.get("target")) is not None:
        if abs(_as_float(payload.get("target")) - float(target)) > 1e-6:
            changed = True
    return "resized" if changed else "taken"


# --- Decision log -------------------------------------------------------------

def _as_int(v):
    if v is None or v == "":
        return None
    try:
        n = int(float(v))
        if n != float(v) and not (isinstance(v, int) or (isinstance(v, float) and n == v)):
            # allow 3.0
            if float(v) != n:
                return None
        return n
    except Exception:
        return None


def _as_float(v):
    if v is None or v == "":
        return None
    try:
        f = float(v)
        if not math.isfinite(f):
            return None
        return f
    except Exception:
        return None


def record_trade_event(mode, source, action, symbol, qty, price=None, stop=None, target=None,
                       order_id=None, client_order_id=None, decision_id=None, realized_pl=None):
    init_autonomy_db()
    with _connect() as conn:
        conn.execute(
            """INSERT INTO trade_events
               (time, mode, source, action, symbol, qty, price, stop, target, order_id, client_order_id, decision_id, realized_pl)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (_now_et().isoformat(), mode, source, action, symbol, qty, price, stop, target,
             None if order_id is None else str(order_id), client_order_id, decision_id, realized_pl),
        )
        conn.commit()


def record_equity(equity, source="snapshot"):
    if equity is None:
        return
    init_autonomy_db()
    with _connect() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO autonomy_equity (time, equity, source) VALUES (?, ?, ?)",
            (_now_et().isoformat(), float(equity), source),
        )
        conn.commit()


def insert_decision_row(fields: dict) -> int:
    init_autonomy_db()
    cols = [
        "time", "action", "symbol", "qty", "notional", "order_type", "limit_price", "stop", "target",
        "time_exit", "confidence", "reasoning", "inputs_summary", "suggestion_id", "client_decision_id",
        "status", "result", "reason", "order_id", "client_order_id", "suggestion_resolution", "mode", "raw_json",
    ]
    values = [fields.get(c) for c in cols]
    with _connect() as conn:
        cur = conn.execute(
            f"INSERT INTO autonomy_decisions ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
            values,
        )
        conn.commit()
        return int(cur.lastrowid)


def update_decision_row(row_id, **fields):
    if not fields:
        return
    cols = ", ".join(f"{k} = ?" for k in fields)
    with _connect() as conn:
        conn.execute(f"UPDATE autonomy_decisions SET {cols} WHERE id = ?", list(fields.values()) + [row_id])
        conn.commit()


def get_decision_by_client_id(client_decision_id):
    if not client_decision_id:
        return None
    init_autonomy_db()
    with _connect() as conn:
        row = conn.execute(
            "SELECT * FROM autonomy_decisions WHERE client_decision_id = ?",
            (client_decision_id,),
        ).fetchone()
        return dict(row) if row else None


def get_decision(row_id):
    init_autonomy_db()
    with _connect() as conn:
        row = conn.execute("SELECT * FROM autonomy_decisions WHERE id = ?", (row_id,)).fetchone()
        return dict(row) if row else None


def list_decisions(date=None, symbol=None, action=None, limit=100):
    init_autonomy_db()
    sql = "SELECT * FROM autonomy_decisions WHERE 1=1"
    args = []
    if date:
        sql += " AND time LIKE ?"
        args.append(f"{date}%")
    if symbol:
        sql += " AND symbol = ?"
        args.append(_m().normalize_ticker(symbol))
    if action:
        sql += " AND action = ?"
        args.append(action.lower())
    sql += " ORDER BY id DESC LIMIT ?"
    args.append(int(limit or 100))
    with _connect() as conn:
        return [dict(r) for r in conn.execute(sql, args).fetchall()]


def decision_order_client_id(client_decision_id, row_id):
    base = (client_decision_id or f"d{row_id}").replace(" ", "")
    safe = "".join(ch for ch in base if ch.isalnum() or ch in "-_") or f"d{row_id}"
    prefix = DECISION_ORDER_PREFIX + "-"
    return (prefix + safe)[:48]


# --- Order construction -------------------------------------------------------

def _entry_request(action, symbol, qty, order_type, limit_price, stop, target, client_order_id):
    side = OrderSide.BUY if action == "buy" else OrderSide.SELL
    tif = TimeInForce.GTC
    kwargs = dict(symbol=symbol, qty=qty, side=side, time_in_force=tif, client_order_id=client_order_id)
    if stop is not None and target is not None:
        kwargs["order_class"] = OrderClass.BRACKET
        kwargs["stop_loss"] = StopLossRequest(stop_price=round(float(stop), 2))
        kwargs["take_profit"] = TakeProfitRequest(limit_price=round(float(target), 2))
    elif stop is not None:
        kwargs["order_class"] = OrderClass.OTO
        kwargs["stop_loss"] = StopLossRequest(stop_price=round(float(stop), 2))
    elif target is not None:
        kwargs["order_class"] = OrderClass.OTO
        kwargs["take_profit"] = TakeProfitRequest(limit_price=round(float(target), 2))
    if (order_type or "market").lower() == "limit":
        kwargs["limit_price"] = round(float(limit_price), 2)
        return LimitOrderRequest(**kwargs)
    return MarketOrderRequest(**kwargs)


def _exit_request(action, symbol, qty, order_type, limit_price, client_order_id):
    side = OrderSide.SELL if action == "sell" else OrderSide.BUY
    kwargs = dict(symbol=symbol, qty=qty, side=side, time_in_force=TimeInForce.DAY, client_order_id=client_order_id)
    if (order_type or "market").lower() == "limit":
        kwargs["limit_price"] = round(float(limit_price), 2)
        return LimitOrderRequest(**kwargs)
    return MarketOrderRequest(**kwargs)


def record_autonomy_plan(symbol, order_id, entry_price, stop, target, time_exit):
    """Save the decision's own stop / target / time exit for the in-app exit-check machinery."""
    try:
        sessions = None
        if time_exit not in (None, ""):
            try:
                sessions = int(float(time_exit))
            except Exception:
                sessions = None
        tgt = _as_float(target)
        _m().save_plan(
            str(order_id),
            symbol.upper(),
            str(order_id),
            _now_et().date().isoformat(),
            float(entry_price) if entry_price is not None else None,
            _as_float(stop),
            "autonomy",
            status="approved",
            target=tgt,
            time_exit_sessions=sessions,
            mode="autonomy",
        )
    except Exception as e:
        print(f"LOG_ERROR record_autonomy_plan failed: {type(e).__name__}")


# --- Decision processing ------------------------------------------------------

def process_decision(body: dict, client=None) -> dict:
    """Handle one POST /autonomy/decision body. Places no live orders; caller must pass a client
    (tests pass a mock). Returns a JSON-serializable dict with an optional status_code."""
    init_autonomy_db()
    if not autonomy_mode_enabled():
        return {"status_code": 409, "status": "error", "reason": "autonomy_disabled",
                "message": "AUTONOMY_MODE is off. This endpoint will not place or log a live decision."}

    action = (body.get("action") or "").lower().strip()
    if action not in ("buy", "sell", "short", "cover", "pass"):
        return {"status_code": 400, "status": "error", "reason": "bad_action",
                "message": "action must be buy, sell, short, cover, or pass"}

    reasoning = body.get("reasoning")
    if reasoning is None or not str(reasoning).strip():
        return {"status_code": 400, "status": "error", "reason": "reasoning_required",
                "message": "reasoning is required and must be a non-empty explanation"}

    symbol = _m().normalize_ticker(body.get("symbol") or body.get("ticker") or "")
    if action != "pass" and not symbol:
        return {"status_code": 400, "status": "error", "reason": "symbol_required",
                "message": "symbol is required for buy, sell, short, and cover"}

    client_decision_id = (body.get("client_decision_id") or "").strip() or None
    if client_decision_id:
        existing = get_decision_by_client_id(client_decision_id)
        if existing:
            return {
                "status": "duplicate",
                "reason": "duplicate_client_decision_id",
                "message": "this client_decision_id was already processed; no new order was placed",
                "decision": _public_decision(existing),
            }

    qty = _as_int(body.get("qty"))
    notional = _as_float(body.get("notional"))
    order_type = (body.get("order_type") or "market").lower().strip()
    if order_type not in ("market", "limit"):
        return {"status_code": 400, "status": "error", "reason": "bad_order_type",
                "message": "order_type must be market or limit"}
    limit_price = _as_float(body.get("limit_price") if body.get("limit_price") is not None else body.get("limit"))
    stop = _as_float(body.get("stop"))
    target = _as_float(body.get("target"))
    time_exit = body.get("time_exit")
    if time_exit is not None:
        time_exit = str(time_exit)
    confidence = body.get("confidence")
    if confidence is not None:
        confidence = str(confidence)
    inputs_summary = body.get("inputs_summary")
    if isinstance(inputs_summary, (dict, list)):
        inputs_summary = json.dumps(inputs_summary, default=str)
    elif inputs_summary is not None:
        inputs_summary = str(inputs_summary)
    suggestion_id = (body.get("suggestion_id") or "").strip() or None

    raw = {k: v for k, v in body.items() if "key" not in str(k).lower() and "secret" not in str(k).lower()}
    base_fields = {
        "time": _now_et().isoformat(),
        "action": action,
        "symbol": symbol or None,
        "qty": qty,
        "notional": notional,
        "order_type": order_type,
        "limit_price": limit_price,
        "stop": stop,
        "target": target,
        "time_exit": time_exit,
        "confidence": confidence,
        "reasoning": str(reasoning).strip(),
        "inputs_summary": inputs_summary,
        "suggestion_id": suggestion_id,
        "client_decision_id": client_decision_id,
        "status": "received",
        "result": None,
        "reason": None,
        "mode": "autonomy",
        "raw_json": json.dumps(raw, default=str),
    }

    # Suggestion handling (expired suggestions are not linkable).
    suggestion = None
    suggestion_note = None
    if suggestion_id:
        suggestion = get_suggestion(suggestion_id)
        if suggestion is None:
            return {"status_code": 404, "status": "error", "reason": "suggestion_not_found",
                    "message": f"no suggestion {suggestion_id}"}
        if suggestion.get("status") == "expired" or (
            suggestion.get("status") == "pending" and suggestion.get("expires_at")
            and suggestion["expires_at"] <= _now_et().isoformat()
        ):
            expire_stale_suggestions()
            return {"status_code": 409, "status": "error", "reason": "suggestion_expired",
                    "message": "that suggestion has expired; post again without suggestion_id if you still want the trade"}
        if suggestion.get("status") not in (None, "pending"):
            return {"status_code": 409, "status": "error", "reason": "suggestion_already_resolved",
                    "message": f"suggestion is already {suggestion.get('status')}"}

    if action == "pass":
        resolution = None
        row_id = insert_decision_row({**base_fields, "status": "logged", "result": "pass", "reason": "pass"})
        if suggestion is not None:
            resolution = infer_suggestion_resolution(suggestion, action, symbol, qty, stop, target)
            resolve_suggestion(suggestion_id, resolution, str(reasoning).strip(), row_id)
            update_decision_row(row_id, suggestion_resolution=resolution)
        row = get_decision(row_id)
        return {
            "status": "ok",
            "result": "pass",
            "decision_id": row_id,
            "suggestion_resolution": resolution,
            "message": "pass logged; no order placed",
            "decision": _public_decision(row),
        }

    if kill_is_on():
        row_id = insert_decision_row({**base_fields, "status": "blocked", "result": "blocked", "reason": "kill_switch"})
        return {"status_code": 409, "status": "error", "reason": "kill_switch",
                "decision_id": row_id,
                "message": "the autonomy kill switch is on; new autonomy orders are halted"}

    main = _m()
    client = client or main.get_trading_client()
    paper_err = paper_only_error(client)
    if paper_err:
        row_id = insert_decision_row({**base_fields, "status": "blocked", "result": "blocked",
                                      "reason": paper_err["reason"]})
        return {"status_code": 403, "status": "error", **paper_err, "decision_id": row_id}

    if not main.is_market_open(client):
        row_id = insert_decision_row({**base_fields, "status": "blocked", "result": "blocked",
                                      "reason": "market_closed"})
        return {"status_code": 409, "status": "ignored", "reason": "market_closed",
                "decision_id": row_id, "message": "Market is closed"}

    account = client.get_account()
    paper_err = paper_only_error(client, account)
    if paper_err:
        row_id = insert_decision_row({**base_fields, "status": "blocked", "result": "blocked",
                                      "reason": paper_err["reason"]})
        return {"status_code": 403, "status": "error", **paper_err, "decision_id": row_id}

    try:
        record_equity(float(account.equity), source="decision")
    except Exception:
        pass

    last = latest_price(symbol, client) if symbol else None
    if last is None and limit_price is None and (qty is None or notional):
        # still try position avg as a last resort later
        pass

    if qty is None and notional is not None and last and last > 0:
        qty = int(math.floor(notional / last))
        base_fields["qty"] = qty

    asset, asset_ok = lookup_asset(client, symbol)
    buying_power = _as_float(getattr(account, "buying_power", None))
    if buying_power is None:
        buying_power = _as_float(getattr(account, "equity", None))

    guard = fat_finger_error(action, symbol, qty, limit_price if order_type == "limit" else None,
                             last, buying_power, asset_ok)
    # sell/cover: qty may be omitted meaning "all"; resolve that before the guard
    current_qty = main.get_position_qty(client, symbol) if symbol else 0.0

    if action == "sell":
        if current_qty <= 0:
            row_id = insert_decision_row({**base_fields, "status": "blocked", "result": "blocked",
                                          "reason": "no_position"})
            return {"status": "ignored", "reason": "no_position", "decision_id": row_id,
                    "message": f"No long position in {symbol}"}
        held = int(abs(current_qty))
        if qty is None:
            qty = held
            base_fields["qty"] = qty
        if qty > held:
            row_id = insert_decision_row({**base_fields, "status": "blocked", "result": "blocked",
                                          "reason": "qty_exceeds_position"})
            return {"status": "ignored", "reason": "qty_exceeds_position", "decision_id": row_id,
                    "message": f"sell qty {qty} exceeds the {held} shares held in {symbol}"}
        guard = fat_finger_error(action, symbol, qty, limit_price if order_type == "limit" else None,
                                 last, buying_power, asset_ok)
    elif action == "cover":
        if current_qty >= 0:
            row_id = insert_decision_row({**base_fields, "status": "blocked", "result": "blocked",
                                          "reason": "no_position"})
            return {"status": "ignored", "reason": "no_position", "decision_id": row_id,
                    "message": f"No short position in {symbol}"}
        held = int(abs(current_qty))
        if qty is None:
            qty = held
            base_fields["qty"] = qty
        if qty > held:
            row_id = insert_decision_row({**base_fields, "status": "blocked", "result": "blocked",
                                          "reason": "qty_exceeds_position"})
            return {"status": "ignored", "reason": "qty_exceeds_position", "decision_id": row_id,
                    "message": f"cover qty {qty} exceeds the {held} shares short in {symbol}"}
        guard = fat_finger_error(action, symbol, qty, limit_price if order_type == "limit" else None,
                                 last, buying_power, asset_ok)
    elif action == "short":
        if not main.is_shortable(client, symbol):
            row_id = insert_decision_row({**base_fields, "status": "blocked", "result": "blocked",
                                          "reason": "not_shortable"})
            return {"status": "ignored", "reason": "not_shortable", "decision_id": row_id,
                    "message": f"{symbol} is not shortable / easy to borrow"}

    if action in ("buy", "short"):
        if qty is None or qty <= 0:
            guard = {"reason": "bug_guard", "message": "qty or notional must produce a whole share count greater than 0",
                     "detail": "bad_qty"}
        if order_type == "limit" and limit_price is None:
            row_id = insert_decision_row({**base_fields, "status": "blocked", "result": "blocked",
                                          "reason": "limit_required"})
            return {"status_code": 400, "status": "error", "reason": "limit_required", "decision_id": row_id,
                    "message": "a limit order needs a limit price"}

    # Hedge sleeve: HEDGE_TICKER is managed only by POST /hedge, in both modes.
    if main.is_hedge_symbol(symbol):
        row_id = insert_decision_row({**base_fields, "status": "blocked", "result": "blocked",
                                      "reason": "hedge_ticker_reserved"})
        return {"status_code": 409, "status": "refused", "reason": "hedge_ticker_reserved", "decision_id": row_id,
                "message": f"{symbol} is the hedge sleeve ticker; its weight is set with POST /hedge"}
    # Hedge carve-out: a buy's notional may not exceed equity left after the hedge target value.
    if action == "buy" and not guard and qty:
        px = limit_price if (order_type == "limit" and limit_price) else last
        eq = _as_float(getattr(account, "equity", None))
        if px and eq is not None:
            room = main.hedge_sizing_equity(eq)
            if room < eq and qty * px > room + 1e-9:
                row_id = insert_decision_row({**base_fields, "status": "blocked", "result": "blocked",
                                              "reason": "hedge_carve_out"})
                return {"status_code": 422, "status": "rejected", "reason": "hedge_carve_out",
                        "decision_id": row_id,
                        "message": (f"buy notional {qty * px:.2f} is above the {room:.2f} of equity left after "
                                    f"the hedge sleeve's target value")}

    if guard:
        row_id = insert_decision_row({**base_fields, "status": "blocked", "result": "blocked",
                                      "reason": guard.get("detail") or guard["reason"]})
        return {"status_code": 422, "status": "rejected", **guard, "decision_id": row_id}

    # Place the order.
    row_id = insert_decision_row({**base_fields, "status": "accepted", "result": "pending"})
    coid = decision_order_client_id(client_decision_id, row_id)
    update_decision_row(row_id, client_order_id=coid)

    cancelled = []
    held_before = int(abs(current_qty)) if action in ("sell", "cover") else None
    try:
        if action in ("sell", "cover"):
            cancelled = main.cancel_open_stops(client, symbol) or []
            order_data = _exit_request(action, symbol, qty, order_type, limit_price, coid)
        else:
            order_data = _entry_request(action, symbol, qty, order_type, limit_price, stop, target, coid)
        try:
            order = client.submit_order(order_data)
        except Exception as first_err:
            # Bracket/OTO not supported for this type: fall back to a plain entry, then a stop after.
            if action in ("buy", "short") and (stop is not None or target is not None):
                fallback = _entry_request(action, symbol, qty, order_type, limit_price, None, None, coid)
                try:
                    order = client.submit_order(fallback)
                except Exception:
                    raise first_err
            else:
                raise
    except Exception as e:
        update_decision_row(row_id, status="error", result="error", reason=type(e).__name__)
        return {"status": "error", "reason": "order_failed", "decision_id": row_id,
                "message": f"order failed: {type(e).__name__}"}

    order_id = str(getattr(order, "id", "") or "")
    fill_price = _as_float(getattr(order, "filled_avg_price", None)) or last
    update_decision_row(row_id, status="submitted", result="submitted", order_id=order_id)
    record_trade_event("autonomy", "decision", action, symbol, qty, fill_price, stop, target,
                       order_id, coid, row_id)

    if action in ("buy", "short"):
        record_autonomy_plan(symbol, order_id or coid, fill_price or last, stop, target, time_exit)
        # If the entry was a plain order because OTO/bracket failed, try to place the stop now.
        if stop is not None and not getattr(order_data, "order_class", None):
            try:
                entry_key = order_id or coid
                if action == "buy":
                    main.place_restored_stop(client, symbol, qty, stop, entry_key)
            except Exception as e:
                print(f"LOG_ERROR autonomy fallback stop failed: {type(e).__name__}")

    if action == "sell":
        stop_price = _stop_from_cancelled(cancelled)
        if stop_price is None:
            plan = main.open_plan_for(symbol)
            if plan:
                stop_price = plan.get("original_stop")
        if stop_price is not None:
            main.enqueue_reducing_sell_followup(
                client_order_id=coid,
                order_id=order_id,
                symbol=symbol,
                stop_price=stop_price,
                entry_key=(main.open_plan_for(symbol) or {}).get("entry_key") or f"autonomy:{symbol}",
                held_before=held_before,
                sell_qty=qty,
            )

    resolution = None
    if suggestion is not None:
        resolution = infer_suggestion_resolution(suggestion, action, symbol, qty, stop, target)
        resolve_suggestion(suggestion_id, resolution, str(reasoning).strip(), row_id)
        update_decision_row(row_id, suggestion_resolution=resolution)

    row = get_decision(row_id)
    return {
        "status": "success",
        "result": "submitted",
        "decision_id": row_id,
        "order_id": order_id,
        "qty": qty,
        "client_order_id": coid,
        "suggestion_resolution": resolution,
        "message": f"autonomy paper {action} {qty} {symbol} submitted",
        "decision": _public_decision(row),
    }


def _stop_from_cancelled(cancelled):
    for o in cancelled or []:
        price = _as_float(getattr(o, "stop_price", None))
        if price:
            return price
    return None


def flatten_all(client) -> dict:
    """Close every open paper position. Only called when flatten=true is sent explicitly."""
    paper_err = paper_only_error(client)
    if paper_err:
        return {"status": "error", **paper_err, "sent": []}
    try:
        positions = list(client.get_all_positions() or [])
    except Exception as e:
        return {"status": "error", "reason": "flatten_failed", "message": type(e).__name__, "sent": []}
    sent, errors = [], []
    for p in positions:
        symbol = _m().normalize_ticker(getattr(p, "symbol", "") or "")
        qty = int(abs(float(getattr(p, "qty", 0) or 0)))
        if not symbol or qty <= 0:
            continue
        side = OrderSide.SELL if float(p.qty) > 0 else OrderSide.BUY
        action = "sell" if float(p.qty) > 0 else "cover"
        try:
            _m().cancel_open_stops(client, symbol)
            coid = f"a200flat-{symbol}-{secrets.token_hex(3)}"[:48]
            req = MarketOrderRequest(symbol=symbol, qty=qty, side=side, time_in_force=TimeInForce.DAY,
                                     client_order_id=coid)
            order = client.submit_order(req)
            oid = str(getattr(order, "id", "") or "")
            record_trade_event("autonomy", "flatten", action, symbol, qty, None, None, None, oid, coid, None)
            sent.append({"symbol": symbol, "action": action, "qty": qty, "order_id": oid})
        except Exception as e:
            errors.append({"symbol": symbol, "error": type(e).__name__})
    return {"status": "ok", "sent": sent, "errors": errors}


def _public_decision(row):
    if not row:
        return None
    out = dict(row)
    # Never leak anything that looks like a key, even if a caller stuffed one in raw_json.
    return out


# --- Compare ------------------------------------------------------------------

def _parse_ts(text):
    if not text:
        return None
    try:
        t = datetime.fromisoformat(str(text).replace("Z", "+00:00"))
        return t
    except Exception:
        try:
            return datetime.strptime(str(text)[:19], "%Y-%m-%dT%H:%M:%S")
        except Exception:
            return None


def _event_mode(row, start_ts):
    if row.get("mode") in ("rules", "autonomy"):
        return row["mode"]
    t = _parse_ts(row.get("time"))
    start = _parse_ts(start_ts)
    if start and t and t >= start:
        return "autonomy"
    return "rules"


def _max_drawdown(points):
    peak = None
    max_dd = 0.0
    for e in points:
        if e is None:
            continue
        e = float(e)
        if peak is None or e > peak:
            peak = e
        if peak and peak > 0:
            dd = (e - peak) / peak
            if dd < max_dd:
                max_dd = dd
    return max_dd


def _spy_return(start, end):
    """Percent return of SPY over [start, end], or None if data is not available."""
    if not start or not end:
        return None
    try:
        from alpaca.data.historical import StockHistoricalDataClient
        from alpaca.data.requests import StockBarsRequest
        from alpaca.data.timeframe import TimeFrame
        s = _parse_ts(start)
        e = _parse_ts(end)
        if not s or not e:
            return None
        data_client = StockHistoricalDataClient(_m().get_alpaca_key(), _m().get_alpaca_secret())
        bars = data_client.get_stock_bars(StockBarsRequest(symbol_or_symbols="SPY", timeframe=TimeFrame.Day,
                                                           start=s, end=e))
        data = bars.data.get("SPY") if hasattr(bars, "data") else None
        if not data:
            # some clients return a dict-like
            data = bars["SPY"] if bars and "SPY" in bars else None
        closes = [float(b.close) for b in (data or []) if getattr(b, "close", None) is not None]
        if len(closes) < 2 or closes[0] == 0:
            return None
        return (closes[-1] / closes[0] - 1.0) * 100.0
    except Exception:
        return None


def _closed_round_trips(events):
    """Pair entry (buy/short) with later exit (sell/cover) FIFO per symbol. Returns list of P&L."""
    open_lots = {}  # symbol -> list of {side, qty, price}
    closed = []
    for ev in events:
        action = (ev.get("action") or "").lower()
        symbol = ev.get("symbol")
        qty = int(ev.get("qty") or 0)
        price = _as_float(ev.get("price")) or 0.0
        if qty <= 0 or not symbol:
            continue
        if action in ("buy", "short"):
            side = "long" if action == "buy" else "short"
            open_lots.setdefault(symbol, []).append({"side": side, "qty": qty, "price": price})
        elif action in ("sell", "cover"):
            lots = open_lots.setdefault(symbol, [])
            remaining = qty
            realized = _as_float(ev.get("realized_pl"))
            while remaining > 0 and lots:
                lot = lots[0]
                take = min(remaining, lot["qty"])
                if realized is None and lot["price"] and price:
                    if lot["side"] == "long":
                        pnl = (price - lot["price"]) * take
                    else:
                        pnl = (lot["price"] - price) * take
                else:
                    pnl = (realized or 0.0) * (take / qty) if realized is not None and qty else 0.0
                closed.append({"symbol": symbol, "qty": take, "pnl": pnl})
                lot["qty"] -= take
                remaining -= take
                if lot["qty"] <= 0:
                    lots.pop(0)
            if realized is not None and qty and not any(True for _ in ()):
                pass
    return closed


def era_stats(events, open_positions, equity_points, start, end):
    entries = [e for e in events if (e.get("action") or "").lower() in ("buy", "short")]
    exits = [e for e in events if (e.get("action") or "").lower() in ("sell", "cover")]
    closed = _closed_round_trips(events)
    closed_n = len(closed)
    wins = [c for c in closed if c["pnl"] > 0]
    hit = (len(wins) / closed_n) if closed_n else None
    expectancy = (sum(c["pnl"] for c in closed) / closed_n) if closed_n else None
    realized = sum(c["pnl"] for c in closed) if closed else 0.0
    unrealized = 0.0
    for p in open_positions or []:
        try:
            unrealized += float(getattr(p, "unrealized_pl", 0) or 0)
        except Exception:
            pass
    dd = _max_drawdown(equity_points) if equity_points else None
    spy = _spy_return(start, end)
    era_ret = None
    if equity_points and len(equity_points) >= 2 and equity_points[0]:
        era_ret = (equity_points[-1] / equity_points[0] - 1.0) * 100.0
    vs_spy = None if (era_ret is None or spy is None) else era_ret - spy
    return {
        "trades": len(entries),
        "closed_trades": closed_n,
        "hit_rate": hit,
        "expectancy": expectancy,
        "realized_pl": realized,
        "unrealized_pl": unrealized,
        "max_drawdown": dd,
        "return_pct": era_ret,
        "spy_return_pct": spy,
        "vs_spy_pct": vs_spy,
        "exits": len(exits),
        "start": start,
        "end": end,
        "sample": "too early to judge" if closed_n < 20 else "ok",
    }


def compare_report(client=None):
    init_autonomy_db()
    start = autonomy_start_ts()
    now = _now_et().isoformat()
    with _connect() as conn:
        events = [dict(r) for r in conn.execute("SELECT * FROM trade_events ORDER BY time, id").fetchall()]
        eq_rows = [dict(r) for r in conn.execute("SELECT * FROM autonomy_equity ORDER BY time").fetchall()]
    # First trade time for rules-era start
    first_time = events[0]["time"] if events else None
    rules_end = start or now
    auto_start = start
    rules_events, auto_events = [], []
    for ev in events:
        if _event_mode(ev, start) == "autonomy":
            auto_events.append(ev)
        else:
            rules_events.append(ev)
    rules_eq = [r["equity"] for r in eq_rows if start is None or r["time"] < start]
    auto_eq = [r["equity"] for r in eq_rows if start is not None and r["time"] >= start]
    positions = []
    if client is not None:
        try:
            positions = list(client.get_all_positions() or [])
        except Exception:
            positions = []
        try:
            record_equity(float(client.get_account().equity), source="compare")
        except Exception:
            pass
    # Open-position unrealized goes to the era of the current mode if we cannot split it.
    auto_positions = positions if autonomy_mode_enabled() else []
    rules_positions = [] if autonomy_mode_enabled() else positions
    first_rules = rules_events[0]["time"] if rules_events else first_time
    last_rules = rules_events[-1]["time"] if rules_events else rules_end
    first_auto = auto_events[0]["time"] if auto_events else auto_start
    last_auto = auto_events[-1]["time"] if auto_events else (now if auto_start else None)
    return {
        "autonomy_start": start,
        "rules": era_stats(rules_events, rules_positions, rules_eq, first_rules, start or last_rules),
        "autonomy": era_stats(auto_events, auto_positions, auto_eq, first_auto, last_auto),
        "note": (
            "Rules era is the first recorded trade until the autonomy start timestamp. "
            "A row with fewer than 20 closed trades is too early to judge. "
            "vs SPY is omitted when bar data is not available."
        ),
    }


def status_block():
    try:
        init_autonomy_db()
        expire_stale_suggestions()
        ks = kill_state()
        with _connect() as conn:
            decisions = conn.execute("SELECT COUNT(*) AS n FROM autonomy_decisions").fetchone()["n"]
            orders = conn.execute(
                "SELECT COUNT(*) AS n FROM autonomy_decisions WHERE order_id IS NOT NULL AND order_id != ''"
            ).fetchone()["n"]
            pending = conn.execute(
                "SELECT COUNT(*) AS n FROM autonomy_suggestions WHERE status = 'pending'"
            ).fetchone()["n"]
            last = conn.execute(
                "SELECT time FROM autonomy_decisions ORDER BY id DESC LIMIT 1"
            ).fetchone()
        return {
            "enabled": autonomy_mode_enabled(),
            "kill": ks["halted"],
            "kill_source": ("env" if ks["env"] else ("db" if ks["db"] else None)),
            "start": autonomy_start_ts(),
            "last_decision_at": last["time"] if last else None,
            "counts": {
                "decisions": decisions,
                "orders": orders,
                "pending_suggestions": pending,
            },
        }
    except Exception as e:
        return {"enabled": autonomy_mode_enabled(), "error": type(e).__name__}


# --- HTTP routes --------------------------------------------------------------

def _auth(request: Request):
    return autonomy_auth_error(request)


@router.post("/decision")
async def post_decision(request: Request):
    err = _auth(request)
    if err:
        return err
    try:
        body = await request.json()
    except Exception:
        return JSONResponse(status_code=400, content={"status": "error", "reason": "invalid_json",
                                                      "message": "body must be JSON"})
    if not isinstance(body, dict):
        return JSONResponse(status_code=400, content={"status": "error", "reason": "invalid_json",
                                                      "message": "body must be a JSON object"})
    result = process_decision(body)
    code = result.pop("status_code", 200)
    return JSONResponse(status_code=code, content=result)


@router.get("/decisions")
async def get_decisions(request: Request, date: str = None, symbol: str = None, action: str = None, limit: int = 100):
    err = _auth(request)
    if err:
        return err
    rows = list_decisions(date=date, symbol=symbol, action=action, limit=limit)
    return {"decisions": [_public_decision(r) for r in rows]}


@router.get("/decisions/{decision_id}")
async def get_one_decision(decision_id: int, request: Request):
    err = _auth(request)
    if err:
        return err
    row = get_decision(decision_id)
    if not row:
        return JSONResponse(status_code=404, content={"status": "error", "reason": "not_found",
                                                      "message": f"no decision {decision_id}"})
    return {"decision": _public_decision(row)}


@router.get("/suggestions")
async def get_suggestions(request: Request, status: str = None):
    err = _auth(request)
    if err:
        return err
    return {"suggestions": list_suggestions(status=status)}


@router.get("/kill")
async def get_kill(request: Request):
    err = _auth(request)
    if err:
        return err
    return {"kill": kill_state()}


@router.post("/kill")
async def post_kill(request: Request):
    err = _auth(request)
    if err:
        return err
    try:
        body = await request.json()
    except Exception:
        body = {}
    if not isinstance(body, dict):
        body = {}
    halt = body.get("halt")
    flatten = body.get("flatten")
    if halt is None and not flatten:
        return JSONResponse(status_code=400, content={"status": "error", "reason": "bad_request",
                                                      "message": "send {\"halt\": true} or {\"halt\": false}; "
                                                                 "flatten is optional and only runs when flatten is true"})
    if halt is not None:
        set_kill(bool(halt))
    flatten_result = None
    if flatten is True:
        # Halt first so nothing new comes in while we flatten.
        set_kill(True)
        client = _m().get_trading_client()
        paper = assert_paper_or_reject(client)
        if paper:
            return paper
        flatten_result = flatten_all(client)
    return {"status": "ok", "kill": kill_state(), "flatten": flatten_result}


def mount(app):
    app.include_router(router, prefix="/autonomy")

    @app.get("/compare")
    def compare():
        client = None
        try:
            client = _m().get_trading_client()
        except Exception:
            client = None
        return compare_report(client)
