"""Parity: the port writes the same bytes as Rook's box scripts on the same inputs.

Runs frozen copies of the box scripts (fixtures/box_reference/) in a temp folder laid out like
/workspace/bot-challenge, runs the port on identical copies, and compares every file."""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from cron.ledgers import challenge, turtle_book
from cron.ledgers.tests import helpers as H

REF = Path(__file__).parent / "fixtures" / "box_reference"


def _layout(root: Path):
    etf, btc = H.turtle_bars()
    H.write_box(root, H.challenge_books(), H.turtle_books(etf))
    (root / "data").mkdir(exist_ok=True)
    (root / "data" / "challenge.json").write_text(json.dumps(H.challenge_bars()))
    (root / "data" / "turtle_etf.json").write_text(json.dumps(etf))
    (root / "data" / "btc.json").write_text(json.dumps({"BTC/USD": btc}))


def _files(root: Path, books) -> dict:
    out = {}
    for bk in books:
        for p in sorted((root / bk).iterdir()):
            out[f"{bk}/{p.name}"] = p.read_bytes()
    return out


def test_challenge_books_byte_identical_to_box_script(tmp_path):
    box, port = tmp_path / "box", tmp_path / "port"
    _layout(box); _layout(port)
    shutil.copy(REF / "run_ch_reference.py", box / "run_ch.py")
    r = subprocess.run([sys.executable, "run_ch.py"], cwd=box, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    bars = challenge.index_bars(json.loads((port / "data" / "challenge.json").read_text()))
    for bot in challenge.BOTS:
        o = json.loads((port / bot / "orders.json").read_text()); L = json.loads((port / bot / "ledger.json").read_text())
        res = challenge.run_book(bot, o, L, bars, H.TODAY, H.PREV)
        json.dump(res["orders"], open(port / bot / "orders.json", "w"), indent=1)
        json.dump(res["ledger"], open(port / bot / "ledger.json", "w"), indent=1)
        with open(port / bot / "equity.csv", "a") as f:
            f.write(res["equity_row"] + "\n")
    a, b = _files(box, challenge.BOTS), _files(port, challenge.BOTS)
    assert a.keys() == b.keys()
    diff = [k for k in a if a[k] != b[k]]
    assert diff == []
    # the fixture really exercised the paths
    dan = json.loads((port / "dan" / "ledger.json").read_text())
    reasons = {c["reason"] for c in dan["closed"]}
    assert reasons == {"stop", "close-stop breach, sold next open"}
    assert any(p.get("pending_exit") for p in dan["positions"])          # CCC flagged for next open
    assert any(p.get("breakeven") for p in dan["positions"])             # EEE +20% rule


def test_turtle_books_byte_identical_to_box_script(tmp_path):
    pytest.importorskip("pandas")
    pytest.importorskip("numpy")
    box, port = tmp_path / "box", tmp_path / "port"
    _layout(box); _layout(port)
    src = (REF / "run_turtle_reference.py").read_text().replace('"/workspace/turtle-backtest"', repr(str(REF)))
    (box / "run_turtle.py").write_text(src)
    r = subprocess.run([sys.executable, "run_turtle.py"], cwd=box, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    etf = json.loads((port / "data" / "turtle_etf.json").read_text())
    btc = json.loads((port / "data" / "btc.json").read_text())["BTC/USD"]
    books = {n: {"ledger": json.loads((port / n / "ledger.json").read_text()),
                 "trades": json.loads((port / n / "trades.json").read_text())} for n in turtle_book.BOOKS}
    # the box's 12-01 script processed BTC only on 12-01 (BTC data cut at 11-30), i.e. btc_through = 11-30
    res = turtle_book.run_session(books, etf, btc, H.TODAY, btc_through=H.PREV)
    for n in turtle_book.BOOKS:
        json.dump(res[n]["ledger"], open(port / n / "ledger.json", "w"), indent=1)
        json.dump(res[n]["trades"], open(port / n / "trades.json", "w"), indent=1)
        with open(port / n / "equity.csv", "a") as f:
            f.write(res[n]["equity_row"] + "\n")
    a, b = _files(box, turtle_book.BOOKS), _files(port, turtle_book.BOOKS)
    diff = [k for k in a if a[k] != b[k]]
    assert diff == []
    tl = json.loads((port / "turtle" / "trades.json").read_text())
    assert [t["ticker"] for t in tl] == ["GLD"] and tl[0]["reason"] == "trail"     # exit exercised
    assert [p["ticker"] for p in json.loads((port / "turtle" / "ledger.json").read_text())["positions"]] == ["QQQ"]  # entry


def test_prep_matches_pandas_bit_for_bit():
    pd = pytest.importorskip("pandas")
    import importlib.util
    spec = importlib.util.spec_from_file_location("box_turtle", REF / "turtle.py")
    T = importlib.util.module_from_spec(spec); spec.loader.exec_module(T)
    etf, btc = H.turtle_bars()
    for bars in list(etf.values()) + [btc]:
        d = pd.DataFrame(bars); d.index = pd.to_datetime(d.t.str[:10])
        d = d.rename(columns={"o": "Open", "h": "High", "l": "Low", "c": "Close"})[["Open", "High", "Low", "Close"]]
        P = T.prep(d); Q = turtle_book.prep(turtle_book.bars_to_series(bars))
        for (_, row), q in zip(P.iterrows(), Q):
            for c in ("entry_lvl", "trail", "atr", "mom"):
                a = row[c]
                assert (q[c] is None) if a != a else (q[c] == a), (c, q["d"])
