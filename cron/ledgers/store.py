"""The job's own copy of the desk ledgers, on HK Connection's Railway volume (LEDGERS_DATA_DIR).

Layout (all plain files, same formats as the box so they diff cleanly):
  state/<bot>/{ledger.json, orders.json, equity.csv}          nine challenge books
  state/turtle/{ledger.json, trades.json, equity.csv}        and state/turtle-btc/...
  state/hk-regime/log.csv
  state/meta.json          seed info, last session done, BTC days processed through
  snapshots/<date>/        state as it was before <date>'s run (reruns restore it first)
  runs/<date>/summary.json what the run did (notes, equity rows, regime row), dry_run: true
  inbox/                   raw box syncs, kept for audit
These are DRY-RUN files: nothing here replaces the box files.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import shutil
from pathlib import Path
from typing import Any, Optional

from .challenge import BOTS
from .turtle_book import BOOKS as TURTLE_BOOKS


def _read(p: Path) -> str:
    with open(p, newline="") as f:          # keep \r\n etc. exactly as on disk
        return f.read()

REGIME = "hk-regime"


def _write(p: Path, text: str) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".tmp")
    with open(tmp, "w", newline="") as f:   # write exactly what we were given (no newline translation)
        f.write(text)
    os.replace(tmp, p)


def jdump(obj: Any) -> str:
    return json.dumps(obj, indent=1)      # the box writes json.dump(..., indent=1)


class Store:
    def __init__(self, root: Path):
        self.root = Path(root)
        self.state = self.root / "state"

    # ------------------------------------------------------------ basics
    def read_text(self, rel: str, default: str = "") -> str:
        p = self.state / rel
        return _read(p) if p.exists() else default

    def read_json(self, rel: str, default: Any = None) -> Any:
        t = self.read_text(rel)
        return json.loads(t) if t.strip() else default

    def write_text(self, rel: str, text: str) -> None:
        _write(self.state / rel, text)

    def write_json(self, rel: str, obj: Any) -> None:
        self.write_text(rel, jdump(obj))

    def meta(self) -> dict:
        return self.read_json("meta.json", {}) or {}

    def set_meta(self, **kw: Any) -> dict:
        m = self.meta(); m.update(kw); self.write_json("meta.json", m); return m

    def seeded(self) -> bool:
        return bool(self.meta().get("seeded_at"))

    # ------------------------------------------------------------ books
    def challenge_books(self) -> dict:
        return {b: {"ledger": self.read_json(f"{b}/ledger.json"), "orders": self.read_json(f"{b}/orders.json")} for b in BOTS}

    def turtle_books(self) -> dict:
        return {b: {"ledger": self.read_json(f"{b}/ledger.json"), "trades": self.read_json(f"{b}/trades.json", [])}
                for b in TURTLE_BOOKS}

    def append_equity(self, book: str, row: str) -> None:
        rel = f"{book}/equity.csv"
        t = self.read_text(rel, "date,equity,cash,open_count,spy_pct_since_start\n")
        if t and not t.endswith("\n"):
            t += "\n"
        self.write_text(rel, t + row + "\n")

    # ------------------------------------------------------------ snapshots
    def snapshot(self, day: str) -> Path:
        dst = self.root / "snapshots" / day
        if dst.exists():
            shutil.rmtree(dst)
        shutil.copytree(self.state, dst)
        return dst

    def has_snapshot(self, day: str) -> bool:
        return (self.root / "snapshots" / day).exists()

    def restore(self, day: str) -> None:
        src = self.root / "snapshots" / day
        if self.state.exists():
            shutil.rmtree(self.state)
        shutil.copytree(src, self.state)

    def prune_snapshots(self, keep: int = 15) -> None:
        d = self.root / "snapshots"
        if d.exists():
            for p in sorted(d.iterdir())[:-keep]:
                shutil.rmtree(p, ignore_errors=True)

    # ------------------------------------------------------------ runs + inbox
    def write_run(self, day: str, name: str, obj: Any) -> None:
        _write(self.root / "runs" / day / name, jdump(obj))

    def read_run(self, day: str, name: str = "summary.json") -> Optional[dict]:
        p = self.root / "runs" / day / name
        return json.loads(p.read_text()) if p.exists() else None

    def run_days(self) -> list[str]:
        d = self.root / "runs"
        return sorted(p.name for p in d.iterdir()) if d.exists() else []

    def save_inbox(self, kind: str, payload: Any) -> str:
        ts = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        name = f"{ts}-{kind}.json"
        _write(self.root / "inbox" / name, jdump(payload))
        return name

    def mark_for(self, day: str) -> Optional[dict]:
        return self.read_json(f"{REGIME}/mark-{day}.json")

    # ------------------------------------------------------------ bundle for Rook
    def bundle(self) -> dict:
        files = {}
        if self.state.exists():
            for p in sorted(self.state.rglob("*")):
                if p.is_file() and not p.name.endswith(".tmp"):
                    files[str(p.relative_to(self.state))] = _read(p)
        return {"dry_run": True, "files": files, "meta": self.meta()}
