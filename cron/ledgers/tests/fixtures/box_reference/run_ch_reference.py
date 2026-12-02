import json,os
D=json.load(open("data/challenge.json")); today="2026-12-01"; prev="2026-11-30"
def bar(s,d): return [b for b in D[s] if b["t"][:10]==d][0]
spy=bar("SPY",today); out={}
for bot in "buffett dan dispatch mark bio rainey duck theme growth".split():
    o=json.load(open(f"{bot}/orders.json")); L=json.load(open(f"{bot}/ledger.json")); notes=[]
    new=[]
    # 1) pending exits from prior close-stop breach: sell at today's open
    for p in list(L["positions"]):
        t=p["ticker"]; b=bar(t,today)
        if p.get("pending_exit"):
            fp=b["o"]; pnl=(fp-p["entry_price"])*p["shares"]; L["cash"]=round(L["cash"]+fp*p["shares"],2)
            L["closed"].append({"ticker":t,"shares":p["shares"],"entry_price":p["entry_price"],"entry_date":p["entry_date"],"exit_price":fp,"exit_date":today,"reason":"close-stop breach, sold next open","pnl":round(pnl,2)})
            o["filled"].append({"side":"SELL","ticker":t,"shares":p["shares"],"fill_price":fp,"fill_date":today,"reason":"close-stop breach sold at open"})
            L["positions"].remove(p); notes.append(f"CLOSE-STOP SELL {t} {p['shares']} @ {fp} pnl {pnl:.2f} cash {L['cash']}")
    # 2) pending orders
    for od in o["pending"]:
        t=od["ticker"]; b=bar(t,today)
        if od.get("condition"):
            if t=="DECK" and b["o"]<=78 and od["dollars"]<=L["cash"]: notes.append("WOULD FILL (unexpected)")
            notes.append(f"{t} standing cond not met (open {b['o']} > 78)"); new.append(od); continue
        if od["side"]=="SELL":
            held=[p for p in L["positions"] if p["ticker"]==t]
            if not held: od["rejected"]="sell of unheld name"; o.setdefault("rejected",[]).append(od); notes.append(f"REJECT SELL {t} unheld"); continue
            notes.append("UNHANDLED SELL "+json.dumps(od)); new.append(od); continue
        # BUY: received 11/22 (Sunday) -> first session = 11/23 open
        rec=od["received"]
        if rec[:10]<today or (rec[:10]==today and rec[11:16]<"09:30"):
            px=b["o"]; d=od["dollars"]
            if d>L["cash"]+1e-9: od["rejected"]="buy larger than cash"; o.setdefault("rejected",[]).append(od); notes.append(f"REJECT {t} ${d} > cash {L['cash']}"); continue
            sh=round(d/px,4); cost=sh*px; L["cash"]-=cost
            mult=0.85 if bot=="growth" else 0.88
            stop=od.get("stop"); exp=od.get("expected_entry")
            if exp is not None and abs(px-exp)>1e-9: stop=round(px*mult,2); notes.append(f"{t} stop reset {od.get('stop')} -> {stop} (fill {px} vs expected {exp})")
            pos={"ticker":t,"shares":sh,"entry_price":px,"entry_date":today,"cost":round(cost,2),"stop":stop,"stop_type":od.get("stop_type"),"target":od.get("target"),"note":od.get("note"),"rules":od.get("rules"),"expected_entry":exp,"high_watermark_stop_raised":False}
            L["positions"].append(pos)
            f=dict(od); f.update(fill_price=px,shares=sh,fill_date=today,filled_at="open",stop=stop); o["filled"].append(f)
            notes.append(f"FILL BUY {t} {sh} @ {px} cost {cost:.2f}")
        else:
            notes.append(f"{t} waits next session"); new.append(od)
    o["pending"]=new
    if L["spy_start"] is None and any(f.get("fill_date")==today and f["side"]=="BUY" for f in o["filled"]): L["spy_start"]=spy["o"]
    # 3) daily checks
    for p in list(L["positions"]):
        t=p["ticker"]; b=bar(t,today); fresh=p["entry_date"]==today
        if p.get("stop") is not None and p["stop_type"]=="intraday" and b["l"]<=p["stop"]:
            fp=min(p["stop"],b["o"]); pnl=(fp-p["entry_price"])*p["shares"]; L["cash"]=round(L["cash"]+fp*p["shares"],2)
            L["closed"].append({"ticker":t,"shares":p["shares"],"entry_price":p["entry_price"],"entry_date":p["entry_date"],"exit_price":fp,"exit_date":today,"reason":"stop","pnl":round(pnl,2)})
            o["filled"].append({"side":"SELL","ticker":t,"shares":p["shares"],"fill_price":fp,"fill_date":today,"reason":"intraday stop touched (low %s)"%b["l"]})
            L["positions"].remove(p); notes.append(f"STOP {t} {p['shares']} @ {fp} pnl {pnl:.2f}"); continue
        if p.get("stop") is not None and p["stop_type"]=="close" and b["c"]<p["stop"]:
            notes.append(f"CLOSE-STOP BREACH {t}: sell next open"); p["pending_exit"]=f"Close {b['c']} < close-stop {p['stop']} on {today}; sell at next session open"
        if p.get("target") and b["h"]>=p["target"]: notes.append(f"TARGET TOUCH {t}!")
        e=p["entry_price"]; rules=p.get("rules")
        if rules and isinstance(rules,list):
            txt=" ".join(rules)
            if "+15%" in txt and b["c"]>=1.15*e: notes.append(f"RULE +15% {t} (breakeven needed)")
            if "+25% above fill price, sell HALF" in txt and b["h"]>=1.25*e: notes.append(f"RULE +25% sell half {t}!")
            thr=1.20 if "+20%" in txt else (1.25 if "+25%" in txt else None)
            if thr:
                hc=max(p.get("highest_close",0),b["c"]); p["highest_close"]=hc
                if b["c"]>=thr*e and not p.get("breakeven"): p["breakeven"]=True; p["stop"]=max(p["stop"],e); notes.append(f"RULE breakeven {t} stop->{p['stop']}")
                if p.get("breakeven"): p["stop"]=max(p["stop"],round(0.8*hc,2))
            if "2x fill" in txt and b["c"]>=2*e: notes.append(f"RULE 2x sell half {t}!")
        pc=bar(t,prev)["c"]; chg=(b["c"]/pc-1)*100
        if fresh: chg=(b["c"]/p["entry_price"]-1)*100
        if abs(chg)>=15: notes.append(f"BIG MOVE {t} {chg:.1f}%")
        p["last_close"]=b["c"]
    L["cash"]=round(L["cash"],2)
    mv=sum(p["shares"]*p["last_close"] for p in L["positions"]); eq=round(L["cash"]+mv,2)
    sp=round((spy["c"]/L["spy_start"]-1)*100,2) if L["spy_start"] else 0
    L["spy_start"]=L["spy_start"]
    json.dump(o,open(f"{bot}/orders.json","w"),indent=1); json.dump(L,open(f"{bot}/ledger.json","w"),indent=1)
    open(f"{bot}/equity.csv","a").write(f"{today},{eq},{L['cash']},{len(L['positions'])},{sp}\n")
    out[bot]=(eq,L["cash"],len(L["positions"]),sp)
    print(bot,eq,L["cash"],len(L["positions"]),f"ret {(eq/2000-1)*100:.2f}%",sp)
    for n in notes: print("   -",n)
    for p in L["positions"]: print("   ",p["ticker"],p["last_close"],f"{(p['last_close']/p['entry_price']-1)*100:.1f}%","stop",p.get("stop"))
json.dump(out,open("data/res.json","w"))
