import json,sys,os,pandas as pd,numpy as np
sys.path.insert(0,"/workspace/turtle-backtest")
import turtle as T
SLIP=T.SLIP
def df(bars):
    d=pd.DataFrame(bars); d.index=pd.to_datetime(d.t.str[:10]); d=d.rename(columns={"o":"Open","h":"High","l":"Low","c":"Close"})
    return d[["Open","High","Low","Close"]]
etf=json.load(open("data/turtle_etf.json")); btc=json.load(open("data/btc.json"))["BTC/USD"]
data={k:T.prep(df(v)) for k,v in etf.items()}
btcfull=T.prep(df(btc)); data["BTC-USD"]=btcfull.loc[:"2026-11-30"]  # 11-23 UTC bar is partial; excluded from processing
spyopen=float(data["SPY"].loc["2026-11-16"].Open); spyclose=float(data["SPY"].loc["2026-12-01"].Close)
def run(name,dirn,tick,days):
    L=json.load(open(f"{dirn}/ledger.json")); tr=json.load(open(f"{dirn}/trades.json")) if os.path.getsize(f"{dirn}/trades.json") else []
    if not isinstance(tr,list): tr=[]
    cash,hwm=L["cash"],L["high_water_mark"]; pos={p["ticker"]:p for p in L["positions"]}
    last={}
    log=[]
    for day in days:
        day=pd.Timestamp(day)
        bars={t:data[t].loc[day] for t in tick if day in data[t].index}
        # BTC bars only on its own dates; ETFs only trading days: handled by index membership
        exited=set()
        for t in list(pos):
            if t not in bars: continue
            b,p=bars[t],pos[t]; stop=max(p["fixed"],b.trail)
            px=b.Open if b.Open<=stop else (stop if b.Low<=stop else None)
            if px is not None:
                f=px*(1-SLIP); cash+=p["shares"]*f
                tr.append(dict(ticker=t,entry_date=p["entry_date"],entry=p["entry"],exit_date=str(day.date()),exit=f,shares=p["shares"],fixed=p["fixed"],pnl=p["shares"]*(f-p["entry"]),reason="gap" if b.Open<=stop else ("fixed" if stop==p["fixed"] else "trail")))
                del pos[t]; exited.add(t); log.append(f"{day.date()} EXIT {t} @ {f:.2f}")
        cands=[]
        for t,b in bars.items():
            if t in pos or t in exited or np.isnan(b.entry_lvl) or np.isnan(b.atr) or b.atr<=0: continue
            if b.High>=b.entry_lvl: cands.append((-(b.mom if not np.isnan(b.mom) else -9),t))
        cands.sort()
        for _,t in cands:
            b=bars[t]; raw=max(b.Open,b.entry_lvl); fill=raw*(1+SLIP); fixed=raw-2*b.atr
            sh=min(T.__dict__.get("RISK",0.02)*hwm/(fill-fixed),cash/fill)
            eqn=cash+sum(q["shares"]*last.get(u,q["entry"]) for u,q in pos.items())
            if sh<=0 or sh*fill<0.05*eqn: log.append(f"{day.date()} SKIP {t}"); continue
            cash-=sh*fill; pos[t]=dict(ticker=t,shares=sh,entry=fill,fixed=fixed,entry_date=str(day.date()),raw_level=raw,atr=b.atr)
            log.append(f"{day.date()} ENTRY {t} {sh:.4f} @ {fill:.2f} fixed {fixed:.2f} atr {b.atr:.2f} lvl {b.entry_lvl:.2f}")
            stop=max(fixed,b.trail)
            if b.Low<=stop:
                f2=stop*(1-SLIP); cash+=sh*f2
                tr.append(dict(ticker=t,entry_date=str(day.date()),entry=fill,exit_date=str(day.date()),exit=f2,shares=sh,fixed=fixed,pnl=sh*(f2-fill),reason="same-bar")); del pos[t]; log.append(f"{day.date()} SAME-BAR STOP {t}")
        for t,b in bars.items(): last[t]=b.Close
        eq=cash+sum(p["shares"]*last[t] for t,p in pos.items()); hwm=max(hwm,eq)
    # mark: BTC latest (partial 11-16) if held
    mark={t:(float(data[t].iloc[-1].Close)) for t in tick}
    if "BTC-USD" in mark: mark["BTC-USD"]=float(btcfull.iloc[-1].Close)
    eq=cash+sum(p["shares"]*mark[t] for t,p in pos.items())
    hwm=max(hwm,eq)
    for t,p in pos.items(): p["last"]=mark[t]; p["next_active_stop"]=float(max(p["fixed"],data[t].iloc[-1].Low))  # placeholder
    L.update(cash=cash,high_water_mark=hwm,positions=list(pos.values()),spy_start=spyopen)
    json.dump(L,open(f"{dirn}/ledger.json","w"),indent=1); json.dump(tr,open(f"{dirn}/trades.json","w"),indent=1)
    spp=round((spyclose/spyopen-1)*100,2)
    with open(f"{dirn}/equity.csv","a") as f: f.write(f"2026-12-01,{eq:.2f},{cash:.2f},{len(pos)},{spp}\n")
    print(name,"equity",round(eq,2),"cash",round(cash,2),"open",len(pos),log)
    return eq
e1=run("main","turtle",["SPY","QQQ","GLD","SLV"],["2026-12-01"])
e2=run("btc","turtle-btc",["SPY","QQQ","GLD","SLV","BTC-USD"],["2026-12-01"])
# note: for btc book 11-16 includes partial BTC bar; check separately
print(data["BTC-USD"].tail(4)[["Open","High","Low","Close","entry_lvl","trail","atr"]])
print("levels for next session:")
for t in ["SPY","QQQ","GLD","SLV"]:
    d=data[t]; h=d.High.tail(20).max(); l=d.Low.tail(10).min()
    pc=d.Close.shift(1); trr=pd.concat([d.High-d.Low,(d.High-pc).abs(),(d.Low-pc).abs()],axis=1).max(axis=1)
    atr=trr.ewm(alpha=1/20,adjust=False,min_periods=20).mean().iloc[-1]
    print(t,"close",d.Close.iloc[-1],"20d high",h,"10d low",l,"ATR",round(atr,3),"fixed if entered at level",round(h-2*atr,2),"dist %",round((h/d.Close.iloc[-1]-1)*100,2))
