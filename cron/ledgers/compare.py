"""Compare the dry-run files with the box files for one session (used by box/fetch_and_compare.py).

Pure functions over {relative path: text} dicts, so the same check works on a GET /ledgers/files
bundle or on a local run. Numbers match when within 0.01 (cash, equity) / 1e-6 (shares, prices).
"""
from __future__ import annotations

import csv
import io
import json
from typing import Any

from .challenge import BOTS
from .regime_log import HEADER
from .turtle_book import BOOKS as TURTLE_BOOKS

NUMERIC_REGIME_COLS = ["qqq_pct", "spy_pct", "hk_equity", "turtle_equity", "turtle_btc_equity"]
# HK equity is read live from HK's Alpaca account, so the box and the job see it minutes apart.
REGIME_TOL = {"hk_equity": 1.0}


def _row(csv_text: str, day: str) -> list[str] | None:
    rows = [r for r in csv.reader(io.StringIO(csv_text or "")) if r and r[0] == day]
    return rows[-1] if rows else None


def _num(x: str) -> float | None:
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def _deep_diff(a: Any, b: Any, path: str = "", tol: float = 1e-6, out: list | None = None) -> list[str]:
    out = [] if out is None else out
    if isinstance(a, dict) and isinstance(b, dict):
        for k in sorted(set(a) | set(b)):
            if k not in a: out.append(f"{path}.{k}: only in dry run")
            elif k not in b: out.append(f"{path}.{k}: only on box")
            else: _deep_diff(a[k], b[k], f"{path}.{k}", tol, out)
    elif isinstance(a, list) and isinstance(b, list):
        if len(a) != len(b):
            out.append(f"{path}: box has {len(a)} items, dry run has {len(b)}")
        for i, (x, y) in enumerate(zip(a, b)):
            _deep_diff(x, y, f"{path}[{i}]", tol, out)
    elif isinstance(a, (int, float)) and isinstance(b, (int, float)) and not isinstance(a, bool):
        if abs(a - b) > tol * max(1.0, abs(a)):
            out.append(f"{path}: box {a} vs dry run {b}")
    elif a != b:
        out.append(f"{path}: box {a!r} vs dry run {b!r}")
    return out


def compare(box: dict, cron: dict, day: str) -> dict:
    """box/cron = {relative path: file text}. Returns {"match": bool, "books": {...}, "regime": {...}}."""
    books = {}
    for b in list(BOTS) + list(TURTLE_BOOKS):
        diffs: list[str] = []
        er_box, er_cron = _row(box.get(f"{b}/equity.csv", ""), day), _row(cron.get(f"{b}/equity.csv", ""), day)
        if er_box is None or er_cron is None:
            diffs.append(f"equity row for {day}: box {'missing' if er_box is None else 'ok'}, dry run {'missing' if er_cron is None else 'ok'}")
        else:
            for i, name in enumerate(["date", "equity", "cash", "open_count", "spy_pct"]):
                x, y = (er_box[i] if i < len(er_box) else ""), (er_cron[i] if i < len(er_cron) else "")
                nx, ny = _num(x), _num(y)
                if (nx is None or ny is None) and x != y or (nx is not None and ny is not None and abs(nx - ny) > 0.011):
                    diffs.append(f"equity.{name}: box {x} vs dry run {y}")
        for name in ("ledger.json", "orders.json", "trades.json"):
            k = f"{b}/{name}"
            if k in box or k in cron:
                try:
                    jb = json.loads(box.get(k) or "null"); jc = json.loads(cron.get(k) or "null")
                except json.JSONDecodeError as e:
                    diffs.append(f"{name}: not JSON ({e})"); continue
                diffs += [f"{name}{d}" for d in _deep_diff(jb, jc)]
        books[b] = {"match": not diffs, "diffs": diffs[:40], "box_row": er_box, "dry_run_row": er_cron}
    rb, rc = _row(box.get("hk-regime/log.csv", ""), day), _row(cron.get("hk-regime/log.csv", ""), day)
    reg: dict[str, Any] = {"box_row": rb, "dry_run_row": rc, "diffs": []}
    if rb is None or rc is None:
        reg["diffs"].append(f"regime row for {day}: box {'missing' if rb is None else 'ok'}, dry run {'missing' if rc is None else 'ok'}")
    else:
        for c in NUMERIC_REGIME_COLS:
            i = HEADER.index(c)
            if rb[i].strip() == rc[i].strip():
                continue
            x, y = _num(rb[i]), _num(rc[i])
            if x is None or y is None or abs(x - y) > REGIME_TOL.get(c, 0.011):
                reg["diffs"].append(f"{c}: box {rb[i]} vs dry run {rc[i]}")
    reg["match"] = not reg["diffs"]
    return {"date": day, "match": all(v["match"] for v in books.values()) and reg["match"], "books": books, "regime": reg}


def to_markdown(res: dict) -> str:
    lines = [f"# Desk ledgers: dry run vs box, {res['date']}", "",
             f"**Overall: {'MATCH' if res['match'] else 'DIFFERENCES FOUND'}** (numeric regime columns only; "
             "Mark's label and Rook's HK text notes aren't compared)", "", "| Book | Match | Box row | Dry-run row |", "|---|---|---|---|"]
    for b, v in res["books"].items():
        lines.append(f"| {b} | {'yes' if v['match'] else 'NO'} | {','.join(v['box_row'] or ['-'])} | {','.join(v['dry_run_row'] or ['-'])} |")
    r = res["regime"]
    lines.append(f"| hk-regime (numbers) | {'yes' if r['match'] else 'NO'} | {','.join(r['box_row'] or ['-'])} | {','.join(r['dry_run_row'] or ['-'])} |")
    for b, v in list(res["books"].items()) + [("hk-regime", r)]:
        if v["diffs"]:
            lines += ["", f"## {b}"] + [f"- {d}" for d in v["diffs"]]
    return "\n".join(lines) + "\n"
