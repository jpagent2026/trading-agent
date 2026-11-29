# Agent 200 autonomy mode

This is the paper-trading judgment layer for Agent 200. It is written for **Duck Bot**, the desk’s existing Druckenmiller-style macro bot, who is the decision maker. The API itself is generic: any caller that holds the autonomy key can post decisions.

Merging this pull request deploys the code to Railway, but it stays **inert** until the user turns it on. Nothing trades under these new rules until both of these are set on Railway:

- `AUTONOMY_MODE=true`
- `AUTONOMY_API_KEY` (a secret the user creates)

Turning it on is the user’s call. Bishop does not set Railway env vars. Rook may remind the user, but does not flip the switch unless the user asks.

This is **paper money only**. The app will refuse to start a trade if the broker URL is not `paper-api.alpaca.markets`, or if the Alpaca account does not look like a paper account.

The current paper account stays in use (about $3,064, no open positions at the time of the plan). There is no new Alpaca account and no paid API.

## What changes when the flag is on

The old risk rules (1% risk, 25% position cap, 8 max positions, shorts off, 3% daily halt, regime veto, required stop, 3 entries a day, 1.5% minimum stop) are **not** enforced on autonomy decisions. The old rule code is still in the app and still used if the flag is off.

Duck Bot states its own size, stop, target, and reasons. Shorting is allowed on this paper account; Alpaca can still refuse a name that is not shortable or easy to borrow.

A fat-finger / bug guard still rejects a broken order (quantity of zero, unknown symbol, a limit price more than 20% away from the last trade, or a notional bigger than Alpaca buying power). That is a bug net, not a risk cap.

Rook’s `/approve` posts are **suggestions** only, not live orders, while the flag is on. Duck Bot may take, resize, or decline each one, with reasoning.

## Key handoff (never put the key in chat or in the repo)

1. The user generates a random key on their own machine, for example:

   ```bash
   python3 -c "import secrets;print(secrets.token_urlsafe(32))"
   ```

   The user then sets `AUTONOMY_API_KEY` to that value on Railway themselves (the Agent 200 service). Bishop does not set this.

2. The user gives the **same** value to Duck Bot through Duck Bot’s masked secret prompt in the Grok Bot app, saved as `AGENT200_AUTONOMY_KEY`. Do not paste it into a chat message, a pull request, or a file in this repository.

3. To rotate: change the Railway var and Duck Bot’s saved secret to a new value. The old key stops working at once.

## Duck Bot’s decision routine

On each scheduled pass (trading days only; stay quiet if nothing has changed):

1. Read the account and desk context. Do not print the key.

   ```bash
   APP=https://trading-agent-production-6d54.up.railway.app

   curl -sS "$APP/status"
   curl -sS "$APP/positions"
   curl -sS "$APP/compare"
   curl -sS -H "Authorization: Bearer ${AGENT200_AUTONOMY_KEY}" "$APP/autonomy/suggestions"
   curl -sS -H "Authorization: Bearer ${AGENT200_AUTONOMY_KEY}" "$APP/autonomy/decisions?limit=20"
   ```

   You may also use the header `X-Autonomy-Key: ${AGENT200_AUTONOMY_KEY}` instead of `Authorization: Bearer ...`.

2. Read the shared pick queue and your own research on the box:

   - `/workspace/research-feeds/picks/queue.jsonl`
   - your notes under `/workspace/research-feeds/` (and your own Duck Bot files)

3. Decide. For every name you act on, and for a pass when you look and stand aside, POST a decision with a non-empty `reasoning` field. Use a stable `client_decision_id` so a retry cannot place the same order twice.

   Buy example:

   ```bash
   curl -sS -X POST "$APP/autonomy/decision" \
     -H "Authorization: Bearer ${AGENT200_AUTONOMY_KEY}" \
     -H "Content-Type: application/json" \
     -d '{
       "action": "buy",
       "symbol": "AAPL",
       "qty": 8,
       "order_type": "market",
       "stop": 250.00,
       "target": 280.00,
       "time_exit": 10,
       "confidence": "high",
       "reasoning": "Concentrated long: leadership is holding, pullback is orderly, and the stop is under the last swing.",
       "inputs_summary": "status equity ~3064; regime from /status; pick queue empty; own note on AAPL",
       "suggestion_id": "sug-optional-id-from-rook",
       "client_decision_id": "duck-2026-11-30-aapl-buy-1"
     }'
   ```

   Pass example (no order is placed):

   ```bash
   curl -sS -X POST "$APP/autonomy/decision" \
     -H "Authorization: Bearer ${AGENT200_AUTONOMY_KEY}" \
     -H "Content-Type: application/json" \
     -d '{
       "action": "pass",
       "symbol": "AAPL",
       "reasoning": "The idea is still valid, but the tape is sloppy today and I will wait.",
       "client_decision_id": "duck-2026-11-30-aapl-pass-1"
     }'
   ```

   Short example (Alpaca still has to agree the name is easy to borrow):

   ```bash
   curl -sS -X POST "$APP/autonomy/decision" \
     -H "Authorization: Bearer ${AGENT200_AUTONOMY_KEY}" \
     -H "Content-Type: application/json" \
     -d '{
       "action": "short",
       "symbol": "XYZ",
       "qty": 5,
       "stop": 42.50,
       "target": 34.00,
       "reasoning": "Crowded long, thesis broken, easy-to-borrow on the broker.",
       "client_decision_id": "duck-2026-11-30-xyz-short-1"
     }'
   ```

   If `suggestion_id` is set, the app marks that Rook suggestion as taken, resized, or declined, using your size, stop, target, and reasoning. Expired suggestions cannot be linked; post again without `suggestion_id` if you still want the trade.

4. After you post, you can read the log — including your reasoning — at `GET /autonomy/decisions` or `GET /autonomy/decisions/{id}`.

## Request body for `POST /autonomy/decision`

| Field | Required | Meaning |
|---|---|---|
| `action` | yes | `buy`, `sell`, `short`, `cover`, or `pass` |
| `symbol` | yes, except a bare `pass` | Ticker, the way Alpaca lists it |
| `qty` or `notional` | for a trade | Whole shares, or a dollar amount that is converted to shares |
| `order_type` | no | `market` (default) or `limit` |
| `limit` or `limit_price` | for a limit order | Limit price |
| `stop` | no | Protective stop the app will try to place with the entry (OTO or bracket) |
| `target` | no | Profit target (bracket take-profit when a stop is also set) |
| `time_exit` | no | Number of full trading sessions to hold, used by in-app exit checks if those are enabled |
| `confidence` | no | Your conviction, in any short form |
| `reasoning` | yes | A non-empty explanation. Passes need this too. |
| `inputs_summary` | no | Short note of what you looked at |
| `suggestion_id` | no | Links this decision to a Rook `/approve` suggestion |
| `client_decision_id` | no, but use it | Your idempotency key; a repeat returns the original result and does not place a second order |

## Turning the flag on and off

Off (default, current behavior):

```
AUTONOMY_MODE=false
```

Leave `AUTONOMY_API_KEY` unset or set; with the flag off, `/approve` still places rule-based paper trades and `/autonomy/decision` will not trade.

On (after the user is ready):

```
AUTONOMY_MODE=true
AUTONOMY_API_KEY=<the key the user generated>
```

Optional:

```
AUTONOMY_KILL=true          # halt new autonomy orders (the /autonomy/kill endpoint can also do this)
AUTONOMY_START=2026-11-30T09:30:00-05:00   # override the start of the autonomy era for /compare
SUGGESTION_TTL_SECONDS=14400               # how long a Rook suggestion stays pending (default 4 hours)
```

A kill switch also lives in the database so it survives a restart. `POST /autonomy/kill` with `{"halt": true}` turns it on. Flattening (`{"halt": true, "flatten": true}`) is only done when `flatten` is sent as true; it closes open paper positions.

`GET /status` includes an `autonomy` block (enabled, kill state, start time, last decision, counts). `GET /compare` shows the rule-based era versus the autonomy era, including vs SPY when that data is available. Until 20 closed trades exist, the row is marked too early to judge.

In-app exit checks stay behind `EXIT_CHECKS_ENABLED` (default off). When that flag is later turned on, autonomy positions use the stop, target, and time exit that Duck Bot set, not the old 2R / 10-day defaults.

## Safeguards that stay on

- Paper-only check on every autonomy order.
- Kill switch (env + endpoint + database).
- Full decision log and `client_order_id` / `client_decision_id` dedupe.
- Fat-finger / bug guard, as described above.
