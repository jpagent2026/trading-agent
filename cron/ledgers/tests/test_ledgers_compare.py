"""Box payload builders and the dry-run vs box comparison Rook uses."""
from __future__ import annotations

import json

from cron.ledgers import compare, job
from cron.ledgers.box import payloads
from cron.ledgers.store import Store
from cron.ledgers.tests import helpers as H

HEAD = "date,regime,top_sectors_1mo,bottom_sectors_1mo,qqq_pct,spy_pct,hk_opened,hk_closed,hk_realized_usd,hk_realized_R,hk_equity,turtle_equity,turtle_btc_equity\n"


def make_box(tmp_path):
    box = tmp_path / "bot-challenge"
    etf, _ = H.turtle_bars()
    H.write_box(box, H.challenge_books(), H.turtle_books(etf))
    for b in ("dan",):
        (box / b / "equity.csv").write_text("date,equity,cash,open_count,spy_pct_since_start\n2026-11-30,1990.0,1000.0,4,-2.23\n")
    reg = tmp_path / "log.csv"; reg.write_text(HEAD)
    bar = tmp_path / "barometer"; (bar / "data").mkdir(parents=True)
    (bar / "2026-12-01.md").write_text("# x\n## 1) Market regime: **RISK-OFF (upgrade watch)**. SPY closed above\n")
    rows = [{"ticker": t, "rank_1m": i + 1} for i, t in enumerate("XLC XLY XLP XLRE XLU XLF XLV XLB XLI XLE XLK".split())]
    (bar / "data" / "sectors_2026-12-01.json").write_text(json.dumps({"rows": rows[::-1]}))
    return box, reg, bar


def test_seed_and_pending_payloads_from_box_files(tmp_path):
    box, reg, bar = make_box(tmp_path)
    p = payloads.seed_payload(box, reg)
    assert p["kind"] == "seed" and p["as_of"] == "2026-11-30" and set(p["books"]) >= {"dan", "turtle", "turtle-btc"}
    assert p["regime_log_csv"] == HEAD
    q = payloads.pending_payload("2026-12-01", box, bar)
    assert [o["ticker"] for o in q["books"]["dan"]["pending"]] == ["AAA", "GGG", "ZZZ", "AAA"]
    assert q["mark"] == {"date": "2026-12-01", "regime": "RISK-OFF (upgrade watch)",
                         "top_sectors_1mo": "XLC|XLY|XLP", "bottom_sectors_1mo": "XLK|XLE|XLI"}
    assert payloads.mark_for("2026-12-02", bar) is None


def test_compare_matches_when_box_and_dry_run_agree_and_flags_differences(tmp_path):
    box, reg, bar = make_box(tmp_path)
    s = Store(tmp_path / "dry"); job.seed(s, payloads.seed_payload(box, reg))
    job.run_for_date(s, H.FakeMD(), H.TODAY)
    files = s.bundle()["files"]
    # pretend the box routine produced exactly the same files
    same = dict(files)
    res = compare.compare(same, files, H.TODAY)
    assert res["match"], compare.to_markdown(res)
    # a different cash figure on the box shows up as a difference
    diff = dict(files)
    rows = diff["dan/equity.csv"].splitlines(); last = rows[-1].split(","); last[2] = str(float(last[2]) + 5)
    diff["dan/equity.csv"] = "\n".join(rows[:-1] + [",".join(last)]) + "\n"
    res2 = compare.compare(diff, files, H.TODAY)
    assert not res2["match"] and any("equity.cash" in d for d in res2["books"]["dan"]["diffs"])
    md = compare.to_markdown(res2)
    assert "DIFFERENCES FOUND" in md and "| dan | NO |" in md
    # regime: Rook's text columns are ignored, numbers compared
    rb = diff["hk-regime/log.csv"].splitlines(); r = rb[-1].split(","); r[1] = "Rook's own words"
    diff["hk-regime/log.csv"] = "\n".join(rb[:-1] + [",".join(r)]) + "\n"
    assert compare.compare(diff, files, H.TODAY)["regime"]["match"]


def test_compare_reports_missing_rows(tmp_path):
    res = compare.compare({}, {}, H.TODAY)
    assert not res["match"] and "missing" in res["books"]["dan"]["diffs"][0]
