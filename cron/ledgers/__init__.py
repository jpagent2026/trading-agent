"""Desk ledger job (paper bookkeeping only, DRY RUN).

Ports the mechanical part of Rook's ~4:30 PM ET desk routine from the box (/workspace/bot-challenge):
  * the nine $2,000 bot-challenge books: pending-order fills at the open, stops, marks, equity rows
  * the Turtle and Turtle + BTC system books
  * the HK regime log row (numbers only; Mark's regime label comes from the box sync)

It never places orders. Its only network calls are GETs to Alpaca market data and Alpaca's market
calendar, using its own LEDGERS_ALPACA_* keys. See cron/ledgers/README.md.
"""
