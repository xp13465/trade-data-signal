# -*- coding: utf-8 -*-
"""HOT 定档调研: 各降亏模式档全维指标(只读, 复用 mine24 权威引擎)"""
import os, sys, json, datetime, traceback
BASE='/Users/linhuichen/code/trade/docs/kelly/analysis/scripts/sim_window_loss_mining_20260822'
ROOT='/Users/linhuichen/code/trade'
sys.path.insert(0, BASE); sys.path.insert(0, ROOT+'/scripts')
import r2_common as R
from sim_core import load, build_mode_pool, passes_fade, active_month_mask, DEFAULT_FILTERS, calc_row, base_key
from mine18_detail import FEATS_PATH
from mine21_bigtour import build_rules
from mine22_joint import build_r2
import mine24_compare as M24M
from loss_rules import MINING_TO_PROD_KEY

TRADES='/tmp/hot-metrics-repro-20261130/skt_recon_1119.json'
S06='/tmp/hot-metrics-repro-20261130/kelly_mode_s06_state_cloud.json'
OUT='/tmp/hot-metrics-repro-20261130/hot_tier_metrics_recon1119.json'

print('[1] load trades', flush=True)
feats=json.load(open(FEATS_PATH))
tr,fIdx=load(TRADES)
print('[2] build_mode_pool A', flush=True)
pool=build_mode_pool(tr,fIdx,'A')
print('pool size',len(pool), flush=True)
mD,eD,rD=len(fIdx),len(fIdx)+1,len(fIdx)+2
R.IDX_PNL,R.IDX_SKEY=len(fIdx)+3,len(fIdx)+4
RATING_RANK={'high':0,'mid':1,'low':2}
SIG_RANK={'buy_backup':0,'buy':1,'buy_aux':2,'buy_special':3}
for t in pool:
    t.append(calc_row(t,fIdx))
    ts=float(t[fIdx['track_score']]) if t[fIdx['track_score']] not in (None,'') else float('inf')
    t.append((-ts, RATING_RANK.get(str(t[fIdx['rating']] or ''),3),
              SIG_RANK.get(str(t[fIdx['signal']] or ''),9), str(t[fIdx['buy_date']] or '')))
R.init(pool,fIdx)
rules=build_rules(feats,fIdx); rules.update(build_r2(fIdx))
prod2min={v:k for k,v in MINING_TO_PROD_KEY.items()}

PRESET={
 'p8':["excludeSpecialBear","n2NovSpecialIndustry","janMidRating","janMidSpecial","k2c5HkChase","r7MayReinforced","excludeAuxCross","greedy15"],
 'p9':["excludeSpecialBear","n2NovSpecialIndustry","janMidRating","janMidSpecial","k2c5HkChase","r7MayReinforced","excludeAuxCross","greedy15","bullAuxBackupStop"],
 'a9':["excludeSpecialBear","n2NovSpecialIndustry","janMidRating","janMidSpecial","k2c5HkChase","r7MayReinforced","excludeAuxCross","greedy15","bullAuxBackupStop","t1LowTurnSpecial","q1QvixLowPct","m1MarginDownBull","v1HighVol20","r1VolRatioLow","k3ConceptBuy","r2bSpecialGlobal","r2gLowRatingQ3"],
 'b9':["excludeSpecialBear","n2NovSpecialIndustry","janMidRating","janMidSpecial","k2c5HkChase","r7MayReinforced","excludeAuxCross","greedy15","bullAuxBackupStop","t1LowTurnSpecial","q1QvixLowPct","m1MarginDownBull","r1VolRatioLow","r2bSpecialGlobal","r2gLowRatingQ3"],
 'c9':["excludeSpecialBear","n2NovSpecialIndustry","janMidRating","janMidSpecial","k2c5HkChase","r7MayReinforced","excludeAuxCross","greedy15","bullAuxBackupStop","n1NorthOutflow","t1LowTurnSpecial","d1LowDivYield","h1VolChgHighA","m1MarginDownBull","p1LowDivBackup","r2bSpecialGlobal"],
 'new14':["r10May6NonMay","greedy15","janMidSpecial","k2c5HkChase","k3ConceptBuy","declinePhaseSpecial","n1NorthOutflow","t1LowTurnSpecial","d1LowDivYield","q1QvixLowPct","h1VolChgHighA","m1MarginDownBull","p1LowDivBackup","r2bSpecialGlobal"],
 'new15':["r10May6NonMay","greedy15","janMidSpecial","k2c5HkChase","k3ConceptBuy","declinePhaseSpecial","n1NorthOutflow","t1LowTurnSpecial","d1LowDivYield","q1QvixLowPct","h1VolChgHighA","m1MarginDownBull","p1LowDivBackup","r2bSpecialGlobal","excludeTierNone"],
}
hist_keys=[k for k in DEFAULT_FILTERS if k!='excludeMonthDummy']
allkeys=sorted({k for v in PRESET.values() for k in v} | {'bullAuxBackupStop','excludeTierNone'})
print('[3] build HITS for',len(allkeys),'keys', flush=True)
HITS={}
for c in allkeys:
    if c=='bullAuxBackupStop':
        HITS[c]={base_key(t,fIdx) for t in pool if (t[2] in ('buy_aux','buy_backup')) and ((t[fIdx['market_tier']] or '')=='牛市·主升')}
    elif c=='excludeTierNone':
        def tt(t):
            v=t[fIdx['track_tier']]
            return 'null' if v is None else str(v)
        HITS[c]={base_key(t,fIdx) for t in pool if tt(t) in ('none','null')}
    elif c in hist_keys:
        f={kk:False for kk in DEFAULT_FILTERS}; f[c]=True
        HITS[c]={base_key(t,fIdx) for t in pool if not passes_fade(t,fIdx,f,active_month_mask(f),mD,eD,rD)}
    elif c in prod2min and prod2min[c] in rules:
        HITS[c]={base_key(t,fIdx) for t in pool if rules[prod2min[c]](t)}
    else:
        raise SystemExit('no predicate for '+c)
    print('   hit',c,len(HITS[c]), flush=True)

groups={}
for t in pool:
    groups.setdefault(str(t[0]),[]).append((base_key(t,fIdx),t))
for sd in groups: groups[sd].sort(key=lambda kt: kt[1][R.IDX_SKEY])
sds=sorted(groups)

def select(block_fn, skip_high=False):
    sel=[]
    for sd in sds:
        blk=block_fn(sd)
        for key,t in groups[sd]:
            if skip_high and str(t[fIdx['rating']] or '')=='high': continue
            if key in blk: continue
            sel.append(t); break
    return sel

s06meta=json.load(open(S06))
s06map={x['date']:x['effective_mode'] for x in s06meta['daily']}
def s06_block(sd):
    md=s06map.get(sd,'new14')
    keys=PRESET['a9'] if md=='a9' else PRESET['new14']
    blk=set()
    for k in keys: blk|=HITS[k]
    return blk

def mode_block(keys):
    blk=set()
    for k in keys: blk|=HITS[k]
    return blk

base_sel=select(lambda sd:set())
base_profit=[float(t[fIdx['profit']] or 0) for t in base_sel]
base_g=sum(p for p in base_profit if p>0); base_l=sum(-p for p in base_profit if p<0)
base_stats=R.stats_of(base_sel)
base_mdd=M24M.max_dd_detail(base_sel,fIdx)
maxsd=max(sds)
def win(sel,days=None,start=None,end=None):
    out=[]
    d0=start
    if days is not None:
        d0=(datetime.date(int(maxsd[:4]),int(maxsd[4:6]),int(maxsd[6:]))-datetime.timedelta(days=days)).strftime('%Y%m%d')
    for t in sel:
        sd=str(t[0])
        if d0 and sd<d0: continue
        if end and sd>end: continue
        out.append(t)
    return out

res={'data':{'trades_file':TRADES,'max_signal_date':maxsd,'pool_n':len(pool),'base':base_stats,'base_mdd':base_mdd,
             'base_gross_profit':round(base_g,2),'base_gross_loss':round(base_l,2)},
     'modes':{}}
for mid,keys in list(PRESET.items())+[('s06',None),('s06p1',None)]:
    try:
        if mid=='s06':
            sel=select(s06_block)
        elif mid=='s06p1':
            sel=select(s06_block,skip_high=True)
        else:
            blk=mode_block(keys); sel=select(lambda sd:blk)
        st=R.stats_of(sel); mdd=M24M.max_dd_detail(sel,fIdx); pk=M24M.peak_pos(sel,fIdx)
        yb=R.yearly_buckets(sel)
        prof=[float(t[fIdx['profit']] or 0) for t in sel]
        g=sum(p for p in prof if p>0); l=sum(-p for p in prof if p<0)
        cutL=(base_l-l)/base_l*100 if base_l>0 else 0
        cutP=(base_g-g)/base_g*100 if base_g>0 else 0
        ratio=(cutL/cutP) if cutP>0 else (999.0 if cutL>0 else 0)
        neg=[y for y,v in yb.items() if v<0]
        tot=st['total']
        maxsh=max((abs(v)/abs(tot) for v in yb.values()), default=0) if tot else 0
        res['modes'][mid]=dict(
            keys=keys, n=st['n'], total=st['total'], winRate=st['winRate'], holding=st['holding'],
            mdd=mdd, peakPosN=pk, rmh_pct=round(tot/(pk*10000)*100,2) if pk else None,
            pf=M24M.pf_of(sel),
            y1=round(R.stats_of(win(sel,365))['total'],2),
            y3=round(R.stats_of(win(sel,365*3))['total'],2),
            y5=round(R.stats_of(win(sel,365*5))['total'],2),
            y10=round(R.stats_of(win(sel,365*10))['total'],2),
            y2026=round(R.stats_of(win(sel,start='20260101'))['total'],2),
            yearly=yb, neg_years=len(neg), pos_years=len(yb)-len(neg),
            worst_year=min(yb.items(),key=lambda kv:kv[1]) if yb else None,
            max_year_share=round(maxsh,3),
            ratio=dict(cutL=round(cutL,2),cutP=round(cutP,2),ratio=round(ratio,2),
                       gross_profit=round(g,2),gross_loss=round(l,2)))
        print('[mode]',mid,json.dumps(res['modes'][mid],ensure_ascii=False)[:260], flush=True)
    except Exception as e:
        print('FAIL',mid,e, flush=True); traceback.print_exc()

json.dump(res,open(OUT,'w'),ensure_ascii=False,indent=1)
print('WROTE',OUT, flush=True)