
# -*- coding: utf-8 -*-
"""HOT 档(a9/b9)权威口径矩阵: 11-19 信号截断 + 11-19 持仓估值(mine24/sim 引擎)。
穷举: presets a9/b9(+p9/new14/s06 对照) × K{1,2} × 费{sim_stamp5(发布口径),lab_etf_main,lab_etf_def,费前} × 周期{all,y1}。
输出 JSON + 表格。
"""
import json, sys, math, datetime
REPO='/Users/linhuichen/code/trade'
sys.path.insert(0, REPO+'/docs/kelly/analysis/scripts/sim_window_loss_mining_20260822')
sys.path.insert(0, REPO+'/scripts')
import sim_core as S
import kelly_posrating as KP
from mine18_detail import FEATS_PATH
from mine21_bigtour import build_rules
from mine22_joint import build_r2
from loss_rules import MINING_TO_PROD_KEY

TRADES='/tmp/hot-metrics-repro-20261130/skt_recon_1119.json'
S06='/tmp/hot-metrics-repro-20261130/kelly_mode_s06_state_cloud.json'
OUT='/tmp/hot-metrics-repro-20261130/hot_metrics_authoritative_matrix.json'
ASOF='20261119'
CUT_Y1='20251119'

FEES={
 'sim_stamp5': dict(commission_rate=0.0003,min_commission=5.0,slippage=0.001,transfer_fee_rate_sh=0.00001,stamp_duty_rate=0.0005),
 'lab_etf_main': KP.FEE_ETF_MAIN,
 'lab_etf_def': dict(commission_rate=0.0003,min_commission=5.0,slippage=0.001,transfer_fee_rate_sh=0.00001,stamp_duty_rate=0.0),
}
PRESET={
 'a9':["excludeSpecialBear","n2NovSpecialIndustry","janMidRating","janMidSpecial","k2c5HkChase","r7MayReinforced","excludeAuxCross","greedy15","bullAuxBackupStop","t1LowTurnSpecial","q1QvixLowPct","m1MarginDownBull","v1HighVol20","r1VolRatioLow","k3ConceptBuy","r2bSpecialGlobal","r2gLowRatingQ3"],
 'b9':["excludeSpecialBear","n2NovSpecialIndustry","janMidRating","janMidSpecial","k2c5HkChase","r7MayReinforced","excludeAuxCross","greedy15","bullAuxBackupStop","t1LowTurnSpecial","q1QvixLowPct","m1MarginDownBull","r1VolRatioLow","r2bSpecialGlobal","r2gLowRatingQ3"],
 'p9':["excludeSpecialBear","n2NovSpecialIndustry","janMidRating","janMidSpecial","k2c5HkChase","r7MayReinforced","excludeAuxCross","greedy15","bullAuxBackupStop"],
 'new14':["r10May6NonMay","greedy15","janMidSpecial","k2c5HkChase","k3ConceptBuy","declinePhaseSpecial","n1NorthOutflow","t1LowTurnSpecial","d1LowDivYield","q1QvixLowPct","h1VolChgHighA","m1MarginDownBull","p1LowDivBackup","r2bSpecialGlobal"],
}
feats=json.load(open(FEATS_PATH))
tr,fIdx=S.load(TRADES)
pool=S.build_mode_pool(tr,fIdx,'A')
mD,eD,rD=len(fIdx),len(fIdx)+1,len(fIdx)+2
RATING={'high':0,'mid':1,'low':2}; SIG={'buy_backup':0,'buy':1,'buy_aux':2,'buy_special':3}
for t in pool:
    ts=float(t[fIdx['track_score']]) if t[fIdx['track_score']] not in (None,'') else float('inf')
    t.append((-ts,RATING.get(str(t[fIdx['rating']] or ''),3),SIG.get(str(t[fIdx['signal']] or ''),9),str(t[fIdx['buy_date']] or '')))
SKEY=len(fIdx)+3
rules=build_rules(feats,fIdx); rules.update(build_r2(fIdx))
prod2min={v:k for k,v in MINING_TO_PROD_KEY.items()}
hist=[k for k in S.DEFAULT_FILTERS if k!='excludeMonthDummy']
allkeys=sorted({k for v in PRESET.values() for k in v})
HITS={}
for c in allkeys:
    if c=='bullAuxBackupStop' or c=='a1BullAllStop':
        HITS[c]={S.base_key(t,fIdx) for t in pool if t[2] in ('buy_aux','buy_backup') and (t[fIdx['market_tier']] or '')=='牛市·主升'}
    elif c in hist:
        f={k:False for k in S.DEFAULT_FILTERS}; f[c]=True
        HITS[c]={S.base_key(t,fIdx) for t in pool if not S.passes_fade(t,fIdx,f,S.active_month_mask(f),mD,eD,rD)}
    elif c in prod2min and prod2min[c] in rules:
        HITS[c]={S.base_key(t,fIdx) for t in pool if rules[prod2min[c]](t)}
    else:
        raise SystemExit('no predicate '+c)

groups={}
for t in pool: groups.setdefault(str(t[0]),[]).append((S.base_key(t,fIdx),t))
for sd in groups: groups[sd].sort(key=lambda kt: kt[1][SKEY])

def select(keys,K):
    blk=set()
    for c in keys: blk|=HITS[c]
    sel=[]
    for sd in sorted(groups):
        n=0
        for key,t in groups[sd]:
            if key in blk: continue
            sel.append((t, 10000.0/max(K,1))); n+=1
            if n>=K: break
    return sel

def buy_fees(budget,close,fp):
    p=close*(1+fp['slippage'])
    if p<=0: return 0.0,0.0
    sh=fp['transfer_fee_rate_sh']
    shares=budget/(p*(1+fp['commission_rate']+sh))
    gross=shares*p; comm=gross*fp['commission_rate']
    if comm<fp['min_commission']:
        shares=(budget-fp['min_commission'])/(p*(1+sh)); comm=fp['min_commission']
    return shares,comm

def sell_fees(shares,close,fp):
    p=close*(1-fp['slippage']); amt=shares*p
    comm=max(amt*fp['commission_rate'],fp['min_commission'])
    sh=fp['transfer_fee_rate_sh']
    return amt-comm-amt*sh-amt*fp['stamp_duty_rate']

def pnl_sim(t,budget,fee,fIdx):
    bp=float(t[fIdx['buy_price']] or 0)
    hold=not str(t[fIdx['sell_date']] or '')
    sp=float(t[fIdx['current_price']] or 0) if hold else float(t[fIdx['sell_price']] or 0)
    if bp<=0 or (hold and sp<=0): return 0.0
    shares,_=buy_fees(budget,bp,FEES[fee])
    return sell_fees(shares,sp,FEES[fee])-budget

def pnl_gross(t,budget,fIdx):
    bp=float(t[fIdx['buy_price']] or 0); hold=not str(t[fIdx['sell_date']] or '')
    sp=float(t[fIdx['current_price']] or 0) if hold else float(t[fIdx['sell_price']] or 0)
    if bp<=0 or sp<=0: return 0.0
    cb=bp/(1+0.001); cs=sp if hold else sp/(1-0.001)
    return budget/cb*cs-budget

def pnl_lab(t,budget,fee,fIdx):
    return KP._recompute_trade(t,fIdx,FEES[fee],budget)['profit']

def mdd_of(sel,pnls,fIdx):
    by={}
    for (t,b),p in zip(sel,pnls):
        sd=str(t[fIdx['sell_date']] or '')
        if not sd: continue
        by[sd]=by.get(sd,0.0)+p
    cum=peak=0.0; mdd=0.0; trough=None; peak_tr=0.0
    for sd in sorted(by):
        cum+=by[sd]
        if cum>peak: peak=cum
        if cum-peak<mdd: mdd=cum-peak; trough=sd; peak_tr=peak
    return round(mdd,2),trough

def stats(sel,fee,fIdx):
    fn = pnl_gross if fee=='before' else (pnl_lab if fee in ('lab_etf_main','lab_etf_def') else pnl_sim)
    pnls=[fn(t,b,fee,fIdx) if fee!='before' else fn(t,b,fIdx) for t,b in sel]
    tot=sum(pnls)
    y1=[p for (t,b),p in zip(sel,pnls) if str(t[fIdx['signal_date']])>=CUT_Y1]
    mdd,tr_=mdd_of(sel,pnls,fIdx)
    return dict(n=len(sel),net=round(tot,2),mdd=mdd,trough=tr_,
                y1_net=round(sum(y1),2),y1_n=len(y1),
                win=round(100.0*sum(1 for p in pnls if p>0)/max(len(pnls),1),1))

res={'asof':ASOF,'file':TRADES,'note':'11-19信号截断+11-19持仓估值; 发布口径=sim_stamp5(etf_def app档含印花万5)','results':{}}
for pk,keys in PRESET.items():
    for K,amt_tag in ((1,''),(2,''),(2,'x10k')):
        sel=select(keys,K)
        if amt_tag=='x10k':
            sel=[(t,10000.0) for t,b in sel]
        for fee in ('sim_stamp5','lab_etf_main','lab_etf_def','before'):
            st=stats(sel,fee,fIdx)
            res['results'][f'{pk}|K{K}{amt_tag}|{fee}']=st
            print(f"{pk}|K{K}{amt_tag}|{fee:12s} net={st['net']:>12,.2f} y1={st['y1_net']:>10,.2f} mdd={st['mdd']:>10,.2f} n={st['n']}")
# S06 dynamic
s06=json.load(open(S06))
s06map={x['date']:x['effective_mode'] for x in s06['daily']}
def s06_block(sd):
    md=s06map.get(sd,'new14'); keys=PRESET['a9'] if md=='a9' else PRESET['new14']
    b=set()
    for c in keys: b|=HITS[c]
    return b
sel=[]
for sd in sorted(groups):
    blk=s06_block(sd)
    for key,t in groups[sd]:
        if key in blk: continue
        sel.append((t,10000.0)); break
for fee in ('sim_stamp5','lab_etf_main','lab_etf_def','before'):
    st=stats(sel,fee,fIdx)
    res['results'][f's06|K1|{fee}']=st
    print(f"s06|K1|{fee:12s} net={st['net']:>12,.2f} y1={st['y1_net']:>10,.2f} mdd={st['mdd']:>10,.2f} n={st['n']}")
json.dump(res,open(OUT,'w'),ensure_ascii=False,indent=1)
print('OUT',OUT)
