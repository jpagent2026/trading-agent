"""HK Connection's wiring of the desk ledger job (cron/ledgers): mounted, isolated, read-only."""
from __future__ import annotations

from fastapi.testclient import TestClient

from cron.ledgers import service
from cron.ledgers.config import LedgerSettings
from cron.ledgers.tests import helpers as H


def test_hk_app_mounts_ledgers_without_changing_hk_endpoints(settings, ledger, broker, engine):
    from hk_connection.app import Runtime, create_app
    rt = Runtime(); rt.settings, rt.ledger, rt.broker, rt.engine = settings, ledger, broker, engine
    c = TestClient(create_app(rt, start_engine=False))
    assert c.get("/ledgers/status").json() == {"service": "desk-ledgers", "loaded": False}
    assert c.get("/status").json()["mode"] == "paper" and c.get("/trades").status_code == 200
    assert rt.ledgers is None                                              # no thread in tests / start_engine=False


def test_hk_snapshot_is_read_only(settings, ledger, broker, engine, client, monkeypatch):
    """With the job loaded, HK's snapshot reads equity + trades and places nothing."""
    from hk_connection.app import Runtime, create_app
    captured = {}

    class Spy(service.LedgerService):
        def __init__(self, s, hk_snapshot=None, **kw):
            captured["snap"] = hk_snapshot; super().__init__(s, hk_snapshot=hk_snapshot, md=H.FakeMD())

    monkeypatch.setattr(service, "LedgerService", Spy)
    Spy.from_env = classmethod(lambda cls, hk_snapshot=None: cls(LedgerSettings(enabled=False), hk_snapshot=hk_snapshot))
    rt = Runtime(); rt.settings, rt.ledger, rt.broker, rt.engine = settings, ledger, broker, engine
    app = create_app(rt, start_engine=True)   # HK's own _startup returns early because rt.ledger is set
    with TestClient(app):
        snap = captured["snap"]()
    assert snap["equity"] == 2000.0 and snap["trades"] == []
    assert not client.submit_order.called and not client.cancel_order_by_id.called
    assert not client.replace_order_by_id.called and not client.close_position.called
