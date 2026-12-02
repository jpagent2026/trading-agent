"""Long-only Turtle breakout portfolio backtest (reproducible, frozen CSV inputs).

Rules (all levels use PRIOR bars only -> no lookahead):
  entry  : stop-entry at max(High[t-N_entry .. t-1]); fill = max(Open_t, level) if High_t >= level
  ATR    : Wilder ATR(20) as of t-1 (TR uses prior close)
  fixed  : fill - 2*ATR, never moves
  trail  : min(Low[t-N_exit .. t-1]), recomputed every bar
  exit   : stop = max(fixed, trail); if Open_t <= stop -> fill at Open, elif Low_t <= stop -> fill at stop
  entry-day: stop checked on the entry bar too (conservative: if Low <= stop we assume stopped out)
  no same-bar re-entry after an exit; no pyramiding; no take-profit
  sizing : shares = risk_pct*HWM / (fill - fixed); HWM = peak of prior-close equity
  no leverage: notional capped at available cash; if cash short, buy what cash allows,
               but skip the signal if that is < 5% of equity (or < 1 share in whole-share mode)
  costs  : slippage 0.05% per side (buy fills *1.0005, sell fills *0.9995), $0 commission
  max_pos: optional cap on open positions; tie-break = higher 126-bar momentum at t-1
"""
import pandas as pd, numpy as np, json

SLIP = 0.0005
MIN_POS_PCT = 0.05     # min position notional as % of equity
END = "2026-11-13"          # last complete bar for every asset (BTC 11-16 bar was partial)
START = "2015-01-01"

def load(t):
    df = pd.read_csv(f"data/{t}.csv", index_col=0, parse_dates=True)
    return df.loc[:END]

def prep(df, n_entry=20, n_exit=10, n_atr=20):
    d = df.copy()
    pc = d.Close.shift(1)
    tr = pd.concat([d.High - d.Low, (d.High - pc).abs(), (d.Low - pc).abs()], axis=1).max(axis=1)
    atr = tr.ewm(alpha=1/n_atr, adjust=False, min_periods=n_atr).mean()   # Wilder
    d["entry_lvl"] = d.High.rolling(n_entry).max().shift(1)
    d["trail"] = d.Low.rolling(n_exit).min().shift(1)
    d["atr"] = atr.shift(1)
    d["mom"] = (d.Close / d.Close.shift(126) - 1).shift(1)
    return d

def run(tickers, start_equity=100_000, risk=0.02, n_entry=20, n_exit=10, max_pos=None,
        fractional=False, start=START):
    data = {t: prep(load(t), n_entry, n_exit) for t in tickers}
    cal = sorted(set().union(*[d.loc[start:].index for d in data.values()]))
    cash, hwm = float(start_equity), float(start_equity)
    pos, trades, eq = {}, [], []
    last_close = {}
    for day in cal:
        bars = {t: d.loc[day] for t, d in data.items() if day in d.index}
        exited = set()
        # 1) exits on positions opened on earlier bars
        for t in list(pos):
            if t not in bars: continue
            b, p = bars[t], pos[t]
            stop = max(p["fixed"], b.trail)
            px = b.Open if b.Open <= stop else (stop if b.Low <= stop else None)
            if px is not None:
                fill = px * (1 - SLIP)
                cash += p["sh"] * fill
                trades.append(dict(ticker=t, entry_date=p["date"], entry=p["entry"], exit_date=day,
                                   exit=fill, shares=p["sh"], fixed=p["fixed"],
                                   pnl=p["sh"] * (fill - p["entry"]),
                                   reason="gap" if px == b.Open and b.Open <= stop else ("fixed" if stop == p["fixed"] else "trail")))
                del pos[t]; exited.add(t)
        # 2) entries
        cands = []
        for t, b in bars.items():
            if t in pos or t in exited or np.isnan(b.entry_lvl) or np.isnan(b.atr) or b.atr <= 0: continue
            if b.High >= b.entry_lvl:
                cands.append((-(b.mom if not np.isnan(b.mom) else -9), t))
        cands.sort()
        for _, t in cands:
            if max_pos and len(pos) >= max_pos: break
            b = bars[t]
            raw = max(b.Open, b.entry_lvl)
            fill = raw * (1 + SLIP)
            fixed = raw - 2 * b.atr
            sh = risk * hwm / (fill - fixed)
            sh = min(sh, cash / fill)          # no leverage: notional <= cash
            if not fractional: sh = np.floor(sh)
            # skip "crumb" fills: when cash is short we buy what cash allows, but only if
            # that is still >= MIN_POS_PCT of current equity (otherwise skip the signal)
            equity_now = cash + sum(q["sh"] * last_close.get(u, q["entry"]) for u, q in pos.items())
            if sh <= 0 or sh * fill < MIN_POS_PCT * equity_now: continue
            cash -= sh * fill
            pos[t] = dict(sh=sh, entry=fill, fixed=fixed, date=day)
            # entry-bar stop check (conservative)
            stop = max(fixed, b.trail)
            if b.Low <= stop:
                f2 = stop * (1 - SLIP); cash += sh * f2
                trades.append(dict(ticker=t, entry_date=day, entry=fill, exit_date=day, exit=f2, shares=sh,
                                   fixed=fixed, pnl=sh * (f2 - fill), reason="same-bar"))
                del pos[t]
        # 3) mark to market
        for t, b in bars.items(): last_close[t] = b.Close
        equity = cash + sum(p["sh"] * last_close[t] for t, p in pos.items())
        hwm = max(hwm, equity)
        eq.append((day, equity, sum(p["sh"] * last_close[t] for t, p in pos.items()) / equity, len(pos)))
    # open trades marked at last close
    for t, p in pos.items():
        trades.append(dict(ticker=t, entry_date=p["date"], entry=p["entry"], exit_date=None, exit=last_close[t],
                           shares=p["sh"], fixed=p["fixed"], pnl=p["sh"] * (last_close[t] - p["entry"]), reason="open"))
    e = pd.DataFrame(eq, columns=["date", "equity", "exposure", "npos"]).set_index("date")
    return e, pd.DataFrame(trades)

def buy_hold(t="SPY", start_equity=100_000, start=START):
    d = load(t).loc[start:]
    sh = start_equity / (d.Open.iloc[0] * (1 + SLIP))
    return pd.DataFrame({"equity": sh * d.Close})

def metrics(e, trades=None, ref_dates=None):
    s = e["equity"]
    if ref_dates is not None:   # sample on NYSE days for comparable Sharpe
        s = s.reindex(s.index.union(ref_dates)).ffill().reindex(ref_dates)
    yrs = (s.index[-1] - s.index[0]).days / 365.25
    tot = s.iloc[-1] / s.iloc[0] - 1
    cagr = (1 + tot) ** (1 / yrs) - 1
    dd = s / s.cummax() - 1
    # longest drawdown duration (calendar days peak -> recovery or end)
    peak_date, longest, cur_peak = s.index[0], 0, s.iloc[0]
    for d, v in s.items():
        if v >= cur_peak: cur_peak, peak_date = v, d
        longest = max(longest, (d - peak_date).days)
    r = s.pct_change().dropna()
    m = dict(final=s.iloc[-1], total_return=tot, cagr=cagr, max_dd=dd.min(), longest_dd_days=longest,
             sharpe=r.mean() / r.std() * np.sqrt(252) if r.std() > 0 else np.nan)
    if trades is not None and len(trades):
        c = trades[trades.reason != "open"]
        w, l = c[c.pnl > 0], c[c.pnl <= 0]
        m.update(trades=len(c), trades_per_year=len(c) / yrs, win_rate=len(w) / len(c),
                 avg_win=w.pnl.mean(), avg_loss=l.pnl.mean(),
                 win_loss_ratio=w.pnl.mean() / abs(l.pnl.mean()),
                 profit_factor=w.pnl.sum() / abs(l.pnl.sum()), open_positions=int((trades.reason == "open").sum()))
    return m

def yearly(e):
    s = e["equity"]
    y = s.groupby(s.index.year).last()
    prev = pd.concat([pd.Series([s.iloc[0]], index=[y.index[0] - 1]), y]).shift(1).dropna()
    return (y / prev.reindex(y.index) - 1)
