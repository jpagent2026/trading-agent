# Agent 200 hedge sleeve

Agent 200 can hold one inverse ETF (env `HEDGE_TICKER`, default `SH`) at a weight that follows Mark's regime call, mirroring Rook's Hedge book. Paper account only.

## POST /hedge

    {"target_weight": 1.0, "regime": "RISK-OFF", "source": "rook"}

| regime   | target_weight |
|----------|---------------|
| RISK-OFF | 1.0           |
| NEUTRAL  | 0.5           |
| RISK-ON  | 0             |

* Any other weight, an unknown regime, a weight that does not match the regime, or a missing source -> 422.
* Auth: the same as /approve, which today has none. Optional: if `HEDGE_API_KEY` is set on the service, a matching `X-Hedge-Key` (or `Authorization: Bearer`) header is required (401 otherwise).
* `GET /hedge` shows the sleeve and the last rebalances; `/status` has a `hedge` block and `/positions` flags `hedge: true`.

## Formulas

    target_value   = max(0, target_weight * equity - 0.01 * equity)
    gap            = target_value - current_value          (current_value = SH market value)
    target 0       -> sell all SH shares held
    |gap| < 0.05 * target_value -> no-op (logged)
    gap > 0        -> BUY  floor(gap / price) shares, market, DAY
    gap < 0        -> SELL floor(-gap / price) shares, market, DAY (never more than held)
    sizing_equity  = max(0, equity - target_value)          (used by every NON-hedge buy)

Non-hedge /approve buys size with `compute_qty(sizing_equity, entry, stop, RISK_PCT)`, so both the 1% risk budget and the 25% cap use the carved-out base. Autonomy-mode buys are refused if qty x price > sizing_equity (only when a hedge target is set).

## Hours

Regular hours only, from the Alpaca clock. A /hedge post outside hours stores the target (pending) and the existing 30-second scheduler loop applies it at the first tick at/after 9:45 ET while the market is open. A /hedge post during hours rebalances right away. There is no automatic drift rebalance between posts; the next /hedge post re-checks against the 5% band.

## Rules

Exempt (hedge ticker only): regime veto, 25% cap, 1%-risk sizing, stop-required (and so the 1.5% minimum stop), exit checks (stop fallback, target, 10-day time stop), missing-stop restore, GTC stop renewal, late-reject / reducing-sell stop restore.

Still applies: long only (shorts stay off); 3% daily-loss halt blocks hedge buys, hedge sells allowed; hedge buys count toward the 3-entries-a-day cap and are blocked by it; the sleeve is 1 of the 8 positions (a new sleeve position is skipped if 8 others are open); the autonomy kill switch blocks hedge buys; a live working SH order blocks a new rebalance.

/approve buys of the hedge ticker and autonomy decisions on it are refused (409 `hedge_ticker_reserved`) so only /hedge manages it. /approve sells of it still work.

## Idempotence

client_order_id = `a200h-YYYYMMDD-<request_seq>-<b|s><qty>`. request_seq only rises when the weight, regime or ticker changes, so a repeated identical post re-uses the same id and is never submitted twice (checked in the hedge_rebalances table, and Alpaca rejects a reused id).

## Ledger

Every decision (submitted, noop, deferred, skipped, duplicate, blocked, error) is a row in the `hedge_rebalances` SQLite table with weight, regime, equity, target and current value, price, qty, result and reason.
