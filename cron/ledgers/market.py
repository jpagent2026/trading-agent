"""Read-only Alpaca access for the ledger job: daily stock bars, daily crypto bars, market calendar.

GET only. There is no order, position or account code here, and a test checks that this module
never builds a non-GET request. Keys come from LEDGERS_ALPACA_* and are only ever put in request
headers, never logged or returned.
"""
from __future__ import annotations

import json
import urllib.parse
import urllib.request
from typing import Callable, Optional

DATA = "https://data.alpaca.markets"
CALENDAR = "https://paper-api.alpaca.markets/v2/calendar"   # same calendar Agent 200 and HK use

Fetch = Callable[[str, dict, dict], dict]   # (url, params, headers) -> parsed JSON


def _urllib_get(url: str, params: dict, headers: dict) -> dict:
    req = urllib.request.Request(url + "?" + urllib.parse.urlencode(params), headers=headers, method="GET")
    with urllib.request.urlopen(req, timeout=40) as r:
        return json.load(r)


class MarketData:
    def __init__(self, key_id: str, secret_key: str, fetch: Optional[Fetch] = None):
        self._hdr = {"APCA-API-KEY-ID": key_id, "APCA-API-SECRET-KEY": secret_key}
        self._fetch = fetch or _urllib_get

    def __repr__(self) -> str:  # never show keys
        return "MarketData(<keys hidden>)"

    def _paged_bars(self, url: str, params: dict) -> dict:
        out: dict[str, list] = {}
        tok = None
        for _ in range(200):
            p = dict(params)
            if tok:
                p["page_token"] = tok
            d = self._fetch(url, p, self._hdr)
            for s, b in (d.get("bars") or {}).items():
                out.setdefault(s, []).extend(b)
            tok = d.get("next_page_token")
            if not tok:
                return out
        raise RuntimeError("too many pages")

    def stock_bars(self, symbols: list[str], start: str, adjustment: str) -> dict:
        """Daily SIP bars, same request shape as the box's fetch.py (no end: Alpaca's free plan
        serves SIP up to 15 minutes ago, which is the final daily bar after the close)."""
        out: dict[str, list] = {}
        syms = sorted(set(symbols))
        for i in range(0, len(syms), 50):
            got = self._paged_bars(f"{DATA}/v2/stocks/bars", {
                "symbols": ",".join(syms[i:i + 50]), "timeframe": "1Day", "start": start,
                "limit": 10000, "adjustment": adjustment, "feed": "sip"})
            for s, b in got.items():
                out.setdefault(s, []).extend(b)
        return out

    def btc_bars(self, start: str) -> list:
        got = self._paged_bars(f"{DATA}/v1beta3/crypto/us/bars",
                               {"symbols": "BTC/USD", "timeframe": "1Day", "start": start, "limit": 10000})
        return got.get("BTC/USD", [])

    def calendar(self, start: str, end: str) -> list[dict]:
        d = self._fetch(CALENDAR, {"start": start, "end": end}, self._hdr)
        return d if isinstance(d, list) else []

    def is_trading_day(self, day: str) -> bool:
        return any(c.get("date") == day for c in self.calendar(day, day))

    def prev_trading_day(self, day: str) -> str:
        import datetime as dt
        start = (dt.date.fromisoformat(day) - dt.timedelta(days=10)).isoformat()
        days = [c["date"] for c in self.calendar(start, day) if c.get("date", "") < day]
        if not days:
            raise RuntimeError(f"no trading day before {day} in Alpaca's calendar")
        return max(days)
