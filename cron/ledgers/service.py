"""Runs the ledger job inside HK Connection: one daemon thread plus read-mostly /ledgers endpoints.

Isolation from HK's trading:
  * nothing here imports HK's engine, broker or scheduler; HK figures arrive through a read-only
    snapshot callable (account equity + trades rows) that HK's app passes in;
  * the thread only starts when LEDGERS_ENABLED=true and every setting checks out, and any error
    in it is caught and shown on /ledgers/status, never raised into HK;
  * the endpoints need LEDGERS_TOKEN (except /ledgers/status, which shows no ledger data).
"""
from __future__ import annotations

import hmac
import logging
import threading
from datetime import datetime, timezone
from typing import Any, Callable, Optional

from fastapi import APIRouter, Header, HTTPException, Query

from . import job, schedule
from .config import LedgerSettings
from .market import MarketData
from .store import Store

log = logging.getLogger("cron.ledgers.service")
POLL_S = 30
CAL_RETRY_S = 300


class LedgerService:
    def __init__(self, settings: LedgerSettings, hk_snapshot: Optional[job.HkSnapshot] = None,
                 md: Optional[MarketData] = None, now: Callable[[], datetime] = lambda: datetime.now(timezone.utc)):
        self.settings = settings
        self.store = Store(settings.data_dir)
        self.md = md or MarketData(settings.key_id, settings.secret_key)
        self.hk_snapshot = hk_snapshot
        self.now = now
        self.thread: Optional[threading.Thread] = None
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self.last_result: Optional[dict] = None
        self.last_error: Optional[str] = None
        self.last_check: Optional[str] = None
        self._not_trading: set[str] = set()
        self._cal_wait_until: Optional[datetime] = None

    @classmethod
    def from_env(cls, hk_snapshot: Optional[job.HkSnapshot] = None) -> "LedgerService":
        return cls(LedgerSettings.from_env(), hk_snapshot=hk_snapshot)

    # ------------------------------------------------------------ thread
    def start(self) -> bool:
        s = self.settings
        if not s.enabled:
            log.info("ledger job disabled (LEDGERS_ENABLED is not true)")
            return False
        probs = s.problems()
        if probs:
            self.last_error = "not started: " + "; ".join(probs)
            log.warning("ledger job %s", self.last_error)
            return False
        self.thread = threading.Thread(target=self._loop, name="ledgers", daemon=True)
        self.thread.start()
        return True

    def shutdown(self) -> None:
        self._stop.set()

    def tick(self) -> Optional[dict]:
        """One scheduler check; returns the run result when it ran (tests call this directly)."""
        now = self.now()
        self.last_check = now.isoformat(timespec="seconds")
        day = schedule.due(now, self.store.meta().get("last_done"), self.settings.run_at_hm())
        if day is None or day in self._not_trading:
            return None
        if self._cal_wait_until and now < self._cal_wait_until:
            return None
        try:
            trading = self.md.is_trading_day(day)
        except Exception as e:
            self.last_error = f"calendar check failed, retrying in 5 min: {type(e).__name__}"
            from datetime import timedelta
            self._cal_wait_until = now + timedelta(seconds=CAL_RETRY_S)
            return None
        if not trading:
            self._not_trading.add(day)
            self.last_result = {"ok": True, "skipped": f"{day} is not a trading day (Alpaca calendar)"}
            return self.last_result
        return self.run(day)

    def run(self, day: str, force: bool = False) -> dict:
        with self._lock:
            try:
                r = job.run_for_date(self.store, self.md, day, self.hk_snapshot, force=force)
            except Exception as e:
                r = {"ok": False, "date": day, "error": f"{type(e).__name__}: {e}"}
            self.last_result = {k: v for k, v in r.items() if k != "summary"}
            self.last_error = None if r.get("ok") else r.get("error")
            if not r.get("ok"):
                # don't hammer: mark the day attempted; Rook can rerun with POST /ledgers/run
                self._not_trading.add(day)
            return r

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.tick()
            except Exception as e:  # never let the thread die or touch HK
                self.last_error = f"{type(e).__name__}: {e}"
                log.exception("ledger tick failed")
            self._stop.wait(POLL_S)

    # ------------------------------------------------------------ status
    def status(self) -> dict:
        s = self.settings
        m = self.store.meta()
        return {"service": "desk-ledgers", "dry_run": True, "enabled": s.enabled,
                "thread_running": bool(self.thread and self.thread.is_alive()),
                "problems": s.problems() if s.enabled else [], "run_at_et": s.run_at,
                "seeded": bool(m.get("seeded_at")), "seed_as_of": m.get("seed_as_of"), "last_done": m.get("last_done"),
                "btc_through": m.get("btc_through"), "last_check": self.last_check,
                "last_result": self.last_result, "last_error": self.last_error, "runs": self.store.run_days()[-15:]}


def _check_token(settings: LedgerSettings, authorization: Optional[str]) -> None:
    if not settings.token:
        raise HTTPException(503, "ledger endpoints are off: LEDGERS_TOKEN is not set")
    got = (authorization or "").removeprefix("Bearer ").strip()
    if not hmac.compare_digest(got.encode(), settings.token.encode()):
        raise HTTPException(401, "bad or missing token")


def make_router(get_service: Callable[[], Optional[LedgerService]]) -> APIRouter:
    r = APIRouter(prefix="/ledgers")

    def svc() -> LedgerService:
        s = get_service()
        if s is None:
            raise HTTPException(503, "ledger job not loaded")
        return s

    @r.get("/status")
    def status() -> dict:
        s = get_service()
        return s.status() if s else {"service": "desk-ledgers", "loaded": False}

    @r.get("/output")
    def output(date: Optional[str] = Query(None), authorization: Optional[str] = Header(None)) -> dict:
        s = svc(); _check_token(s.settings, authorization)
        day = date or s.store.meta().get("last_done")
        out = {"dry_run": True, "date": day, "summary": s.store.read_run(day) if day else None,
               "error": s.store.read_run(day, "error.json") if day else None}
        if out["summary"] is None and out["error"] is None:
            raise HTTPException(404, f"no run for {day}")
        return out

    @r.get("/files")
    def files(authorization: Optional[str] = Header(None)) -> dict:
        s = svc(); _check_token(s.settings, authorization)
        return s.store.bundle()

    @r.post("/sync")
    def sync(payload: dict, authorization: Optional[str] = Header(None)) -> dict:
        s = svc(); _check_token(s.settings, authorization)
        kind = payload.get("kind")
        with s._lock:
            try:
                s.store.save_inbox(str(kind), payload)
                if kind == "seed":
                    return job.seed(s.store, payload)
                if kind == "pending":
                    return job.merge_pending(s.store, payload)
            except (job.SyncError, ValueError) as e:
                raise HTTPException(422, str(e))
        raise HTTPException(422, "kind must be 'seed' or 'pending'")

    @r.post("/run")
    def run(date: str = Query(...), force: bool = Query(False), authorization: Optional[str] = Header(None)) -> dict:
        """Run (or rerun) one session's DRY-RUN bookkeeping now. Writes only the job's own files."""
        s = svc(); _check_token(s.settings, authorization)
        if s.settings.problems():
            raise HTTPException(503, "; ".join(s.settings.problems()))
        r = s.run(date, force=force)
        return {k: v for k, v in r.items() if k != "summary"} | {"summary": r.get("summary")}

    return r
