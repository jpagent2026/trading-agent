# Desk ledger job (DRY RUN)

This moves the **mechanical** part of Rook's ~4:30 PM ET desk routine off the box. It runs on
Railway inside HK Connection and writes **its own dry-run copy** of the files. It never replaces
the box files, never places orders, and calls no paid APIs.

| What | Box today | This job |
|---|---|---|
| Nine $2,000 challenge books (fills at the open, intraday and close stops, rule stops, marks, equity rows) | `run_ch_MMDD.py`, re-dated by hand each day | `challenge.py`, a line-for-line port with the date as a parameter |
| Turtle and Turtle + BTC books (breakout entries, 2×ATR and 10-day trail exits, equity rows) | `run_turtle_MMDD.py` + `turtle-backtest/turtle.py` | `turtle_book.py`, plain Python (no pandas) that matches pandas bit for bit |
| HK regime log row (QQQ %, SPY %, HK opened/closed/realized, HK equity, Turtle equity) | Rook types it into `.rook-private/hk-regime/log.csv` | `regime_log.py`. Mark's regime label and sectors still come from the box (see "Sync") |
| New picks (pending orders), Mark's regime label, hedge book, referee, crowding, post-mortems, scorecard | bots and Rook | **not moved**: these need judgment or Rook's other tools |

Exit checks stay in Agent 200 (PR #12). The job doesn't touch them.

## Why inside HK Connection, not a separate Railway cron service

Railway can't read or write the box, and a cron service has no web address while it isn't running.
So a separate cron service could neither receive the bots' new picks nor show Rook its output
without a second, always-on service, and that would cost more than the quote. The job therefore
runs as a background thread in HK Connection (already always on, already has a `/data` volume)
and adds a few `/ledgers` endpoints:

| Endpoint | Token | What |
|---|---|---|
| `GET /ledgers/status` | no | on/off, last session done, last error. No ledger data and never any key |
| `GET /ledgers/output?date=YYYY-MM-DD` | yes | that session's run summary (notes, equity rows, regime row) |
| `GET /ledgers/files` | yes | every dry-run file (same formats as the box) for comparing |
| `POST /ledgers/sync` | yes | the box sends `seed` (once) or `pending` (daily new picks + Mark's label) |
| `POST /ledgers/run?date=...&force=true` | yes | run or rerun one session's dry-run bookkeeping now (a rerun restores that day's pre-run snapshot first, so rows aren't doubled) |

The token is `LEDGERS_TOKEN`, sent as `Authorization: Bearer ...`. With no token set, every
endpoint except `/status` answers 503.

Isolation from HK's trading: the job doesn't import HK's engine, broker or rules, and it uses its
own data keys. It reads HK's account equity and trades table for the log through a read-only
callback, and it runs in its own thread with every error caught. HK's trading code, risk rules and
schedule are unchanged, and so is Agent 200 (none of its files are touched).

## When it runs

Weekdays at 4:30 PM **New York time** (`LEDGERS_RUN_AT`, default `16:30`). It checks Alpaca's
market calendar first, so NYSE holidays are skipped and half days still run after the close.
All timing is done in America/New_York, so the switch to and from daylight saving time needs nothing.
If HK restarted late, the job catches up any time until 11:30 PM ET. It runs once per session.

(If you ever run `python -m cron.ledgers.run cron` as a standalone Railway cron instead, schedule
`30 20,21 * * 1-5` in UTC. 4:30 PM ET is 21:30 UTC in winter and 20:30 UTC in summer. Each run
checks the New York clock, so the slot that lands outside 4:20–5:20 PM ET does nothing.)

## Sync with the box

- **Seed once:** `python -m cron.ledgers.box.push_to_railway seed` uploads the box's books,
  equity files, Turtle trades and the regime log as of the last session in the box files. After
  that, the job keeps its own copy. To start over, run `seed --replace`.
- **Daily, about 4:15 PM ET:** `python -m cron.ledgers.box.push_to_railway pending` sends each bot's
  pending orders plus Mark's regime label and his 1-month top and bottom sectors (from his
  barometer files). It's safe to repeat: an order already pending, filled or rejected in the dry-run
  copy is ignored. Cancelling an order on the box isn't synced; re-seed if that happens.
- **Compare, after both routines (about 5:00 PM ET):** `python -m cron.ledgers.box.fetch_and_compare`
  downloads `/ledgers/files` and `/ledgers/output` and compares them with `/workspace/bot-challenge`
  and the regime log. It writes `/workspace/ledgers-dryrun/<date>/compare.md` and exits with 0 if
  everything matched. It only GETs and never writes to the box books.

All three read `LEDGERS_TOKEN` from the environment, never from the command line. `LEDGERS_URL`
defaults to `https://hk-connection-production.up.railway.app`.

## Setup steps (the user does these; nothing is created or changed by the PR)

> **Cost:** no new Railway service and no new volume. The job adds about 0.04–0.1 CPU-seconds per
> run and keeps roughly 7 MB more memory in HK after a run. Files grow by about 3 MB at most,
> because 15 days of snapshots are kept. At Railway's rates ($20/vCPU-month, $10/GB-month of RAM,
> $0.15/GB-month of volume) that's **about $0.07 a month at most**, which is under the $0.20
> quote. A separate cron service with its own 1 GB volume would be the ~$0.20/month option, but
> it can't take syncs or serve output by itself, so it isn't the recommended setup.
> **The user okays this before any variable is set.**

1. Merge the PR (Rook). Railway redeploys from main. With `LEDGERS_ENABLED` unset, nothing runs,
   and `/ledgers/status` shows `"enabled": false`.
2. On your own computer, make a long random token. Example:
   `python3 -c "import secrets; print(secrets.token_urlsafe(32))"`.
   Don't paste it into any chat.
3. Railway → **HK Connection** service → **Variables**, add:
   - `LEDGERS_ENABLED` = `true`
   - `LEDGERS_TOKEN` = the token from step 2
   - `LEDGERS_ALPACA_KEY_ID` and `LEDGERS_ALPACA_SECRET_KEY` = the **research data keys** (the same
     values as `RESEARCH_ALPACA_*` on the box). Not HK's or Agent 200's trading keys; the job
     refuses a key that matches a trading key it can see.
   - Leave `LEDGERS_DRY_RUN` unset (it defaults to true, and false is refused in this version).

   Saving variables restarts HK Connection, so do it after 5:20 PM ET or on a weekend, not while
   HK is trading. Then check **Settings → Volumes**: HK should already have a volume at `/data`
   (its trade ledger already survives redeploys). The job writes to `/data/ledgers`.
4. Put the same token on the box as `LEDGERS_TOKEN` through the box's secure secret flow, never in
   chat.
5. After that day's box routine has finished, run the one-time seed (step "Seed once" above). Check
   `GET /ledgers/status`, which should show `"seeded": true`.
6. Rook adds the 4:15 PM `pending` push and the 5:00 PM `fetch_and_compare` to his routine. After a
   few matching days he decides, with the user, whether the job becomes the source of truth. That
   would be a separate PR; this one can't overwrite box files.

To switch it off, set `LEDGERS_ENABLED=false` (or delete it). HK keeps trading exactly as before.

## Known differences from the box (deliberate, all flagged in the compare report)

- **BTC bars:** the box's Turtle + BTC script cut BTC data at yesterday but only processed today's
  date (or the weekend dates on Mondays), so weekday BTC bars were never checked for entries or
  exits. The job processes every complete UTC BTC day since its last run. Today the BTC book
  holds no BTC, so the numbers are the same; if a weekday BTC breakout happens, the job will act
  on it and the box won't.
- **Missing bars:** the box script crashes if any ticker lacks a bar. The job keeps that order
  waiting, or keeps the position's last mark, and adds a `NO BAR` note. A missing SPY or Turtle
  ETF bar fails the whole run (fail closed) and nothing is written.
- **HK columns** in the regime log are counts and dollars ("3", "-2.94"), not Rook's hand-written
  notes. HK equity is read live at run time, so the compare allows a $1 difference.

## Running it on the box (no Railway needed)

```
python -m cron.ledgers.run seed-from-box --data-dir /tmp/ledgers-test --as-of 2026-12-01
python -m cron.ledgers.run pending-from-box --data-dir /tmp/ledgers-test
python -m cron.ledgers.run run --data-dir /tmp/ledgers-test --date 2026-12-02 --hk-url https://hk-connection-production.up.railway.app
python -m cron.ledgers.box.fetch_and_compare --local /tmp/ledgers-test --date 2026-12-02
```
Uses `LEDGERS_ALPACA_*` or the box's `RESEARCH_ALPACA_*` keys (GET market data only, never printed).
