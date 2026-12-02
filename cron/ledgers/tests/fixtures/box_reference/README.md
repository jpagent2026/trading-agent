Frozen copies of the box scripts the dry-run job is ported from, used only by test_ledgers_parity.py:

- `run_ch_reference.py`   = /workspace/bot-challenge/run_ch_1201.py (Rook's challenge-book script for 2026-12-01)
- `run_turtle_reference.py` = /workspace/bot-challenge/run_turtle_1201.py (Turtle books, 2026-12-01)
- `turtle.py`             = /workspace/turtle-backtest/turtle.py (indicator prep used by the Turtle script)

They are copied unchanged. The parity test runs them on fixture ledgers and fixture bars dated
2026-11-30 / 2026-12-01 (the dates hardcoded in the copies) and checks the port writes the same bytes.
Never imported by the app.
