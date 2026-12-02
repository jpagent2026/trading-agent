"""Settings for the desk ledger job, from environment variables. Nothing here is a secret's value."""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Optional


def _bool(name: str, default: bool) -> bool:
    v = os.getenv(name)
    if v is None or v.strip() == "":
        return default
    return v.strip().lower() in ("1", "true", "yes", "on")


@dataclass
class LedgerSettings:
    enabled: bool = False            # LEDGERS_ENABLED: start the daily thread inside HK Connection
    dry_run: bool = True             # LEDGERS_DRY_RUN: must stay true in this version
    data_dir: Path = Path("/data/ledgers")
    token: str = ""                  # LEDGERS_TOKEN: bearer token for /ledgers/sync and the output GETs
    key_id: str = ""                 # LEDGERS_ALPACA_KEY_ID: market-data + calendar GETs only
    secret_key: str = ""             # LEDGERS_ALPACA_SECRET_KEY
    run_at: str = "16:30"            # LEDGERS_RUN_AT, America/New_York
    hk_trading_key_id: str = ""      # HK_ALPACA_PAPER_KEY_ID (only compared, never used)

    @classmethod
    def from_env(cls) -> "LedgerSettings":
        base = Path(os.getenv("HK_DATA_DIR", "/data")) / "ledgers"
        s = cls(
            enabled=_bool("LEDGERS_ENABLED", False),
            dry_run=_bool("LEDGERS_DRY_RUN", True),
            data_dir=Path(os.getenv("LEDGERS_DATA_DIR", str(base))),
            token=os.getenv("LEDGERS_TOKEN", "").strip(),
            key_id=os.getenv("LEDGERS_ALPACA_KEY_ID", "").strip(),
            secret_key=os.getenv("LEDGERS_ALPACA_SECRET_KEY", "").strip(),
            run_at=(os.getenv("LEDGERS_RUN_AT", "16:30").strip() or "16:30"),
            hk_trading_key_id=os.getenv("HK_ALPACA_PAPER_KEY_ID", "").strip(),
        )
        return s

    def problems(self) -> list[str]:
        """Reasons the daily thread must not start (empty list = OK). Never includes key values."""
        out = []
        if not self.dry_run:
            out.append("LEDGERS_DRY_RUN=false is not supported in this version; the job only writes its own dry-run files")
        if not (self.key_id and self.secret_key):
            out.append("LEDGERS_ALPACA_KEY_ID / LEDGERS_ALPACA_SECRET_KEY not set")
        trading = {self.hk_trading_key_id} | {os.getenv(n, "").strip() for n in ("ALPACA_API_KEY", "ALPACA_PAPER_KEY_ID")}
        if self.key_id and self.key_id in (trading - {""}):
            out.append("LEDGERS_ALPACA_KEY_ID matches a trading app's key; use the research data keys instead")
        if not self.token or len(self.token) < 24:
            out.append("LEDGERS_TOKEN not set (or shorter than 24 characters)")
        try:
            h, m = (int(x) for x in self.run_at.split(":"))
            if not (16 <= h <= 22 and 0 <= m < 60):
                raise ValueError
        except ValueError:
            out.append("LEDGERS_RUN_AT must be HH:MM between 16:00 and 22:59 ET")
        return out

    def run_at_hm(self) -> tuple[int, int]:
        try:
            h, m = (int(x) for x in self.run_at.split(":"))
            return h, m
        except ValueError:
            return 16, 30
