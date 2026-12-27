#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""同标的重叠信号调研: 频率量化 + A-F 处理方案对比(基准 v1.1.7)

【目的】回答用户 2026-12-27 三问:
  ① 同一标的连续两天/短期内重复出信号有多常见?
  ② 按「风险平均/资金等分」的仓位逻辑, 有没有更优的处理?
  ③ 面对同标的未平仓又出信号, 应该跳过/加仓/设上限/择优/按风险加权? 用真实回测数据选。

【数据快照】2026-12-27 16:45 云端生成(覆盖信号至 2026-12-25):
  signal_kelly_trades.json / signal_kelly_backtest.json / kelly_mode_s06_state.json /
  kelly_loss_features.json / accum_nav_map.json / etf/{code}-all.json。
  本机 2026-12-27 的 static-site/data 停在 2026-11-06(旧), 本脚本默认读 <repo>/static-site/data;
  复现本次报告请用 --data-dir 指向云上快照副本(见报告 §复现)。

【基准 v1.1.7】S06 动态基座(a9/new14 按日切) + K=1 每日 top1 + 每日资金池等分(K=1→每笔1万)
  + 卖出模式: A=固定10交易日(实盘/仿真 nextday 链的 D+10 口径) / G=指数卖出信号(Kelly 区默认玩法,
  P≤3d 强平 cap=10万)。基线逐位对账(2026-12-27 快照):
    A 模式 all: net=+150,110.7972 (n=595, mdd=20,113.5061)
    G 模式 all: net=+128,590.6214 (n=632, mdd=24,784.5557, P3d cap=10万)
  与前端同构复现脚本(切片 common.js/lab.js 的 trade-method-final-repro.mjs, 补 _kellyNavReadyNow 桩)
  逐位一致。历史锚点 +100,572/+83,718(2021+ 验段)是 mine28 引擎 + NEW14+1 口径, 非本前端引擎,
  当前数据用 A 模式 raw + NEW14+1 复现为 +97,038.7/+78,829.0(方向与量级一致, 差值为数据快照增长)。

【重要修正】docs/kelly/analysis/scripts/kelly_s06_offbase_verify.py 的 buyWeekday 把 Python
  weekday(0=周一) 又套了一层 JS (jsDay+6)%7 → 周一=6/周二=0, 与 lab.js 0=周一 差一天;
  本脚本已修正(直接返回 weekday()), 修正后 pool/kept 与前端逐位一致(2636/595/632)。
  旧脚本只作方向/量级交叉验证, 其数字不作为权威; s06 分段报告如需精确值应重跑。

【复现】
  python3 docs/kelly/analysis/scripts/same_etf_signal_research_20261228.py --phase 1
  python3 docs/kelly/analysis/scripts/same_etf_signal_research_20261228.py --phase 2 --assert-baseline
  # 数据快照覆盖: --data-dir /path/to/cloud-data --calendar /path/to/trade_dates.txt
【产物】报告 docs/kelly/analysis/same-etf-consecutive-signal-20261228.md(同批四件套)
"""
import argparse, bisect, collections, datetime, json, math, os, statistics, sys

def _find_repo():
    p=os.path.abspath(os.path.dirname(__file__))
    for _ in range(8):
        if os.path.exists(os.path.join(p,'CLAUDE.md')) or os.path.exists(os.path.join(p,'data','trade_dates.txt')):
            return p
        p=os.path.dirname(p)
    return os.path.abspath(os.path.join(os.path.dirname(__file__),'..'))

REPO=_find_repo()
_early=argparse.ArgumentParser(add_help=False)
_early.add_argument('--data-dir', default=os.environ.get('SAME_ETF_DATA_ROOT', os.path.join(REPO,'static-site','data')))
_early.add_argument('--calendar', default='')
_ea,_=_early.parse_known_args()
DATA_DIR=_ea.data_dir.rstrip('/')+'/'
CAL_PATH=_ea.calendar
TD=json.load(open(os.path.join(DATA_DIR,'signal_kelly_trades.json')))
BT=json.load(open(os.path.join(DATA_DIR,'signal_kelly_backtest.json')))
FEAT=json.load(open(os.path.join(DATA_DIR,'kelly_loss_features.json')))
print(f"[data] backtest_generated_at={BT.get('generated_at')} data_dir={DATA_DIR}", file=sys.stderr)

S06=None; s06byDate={}
def set_s06(path):
    global S06, s06byDate
    S06=json.load(open(path))
    s06byDate={}
    for r in S06['daily']:
        s06byDate[str(r['date'])]=r.get('effective_mode')

fields=TD['fields']; fIdx={f:i for i,f in enumerate(fields)}
BUY_AMT=TD['buy_amount'] or 10000
perio=BT['config']['periods']; cutoffs=BT['config']['period_cutoffs']
sellModes=BT['config']['sell_modes']
quads=TD['quadrants']

# ---- S06 快照: date->effective_mode(set_s06 注入) ----
def s06base(dateStr):
    return s06byDate.get(str(dateStr))

# ---- 58 键全集 + 预设键集 ----
FRONT=['excludeAux','marketTiming','excludeMonth','excludeRatingLow','excludeAuxCross',
 'excludeSpecialBear','legacyMa60Special','declinePhaseSpecial','excludeSpecialBearCyb','bullAuxBackupStop']
GATE=['n1MarTueHigh','n2NovSpecialIndustry','r8PureNonMay','n3NovSpecialMon','n4AMay',
 'r7MayReinforced','n5MayVlow','n6MidMay','r10May6NonMay',
 'v4cSimple','v4b','greedy7','v4d','v4j','v4i','greedy10','v4f','v4g','v4m','v4k','greedy15',
 'a5NovMidSpecial','a45NovMidLateSpecial','janMidRating','janMidSpecial','k2c5HkChase','k3ConceptBuy']
T1KEYS=['r2gLowRatingQ3','n1NorthOutflow','t1LowTurnSpecial','d1LowDivYield','q1QvixLowPct',
 'h1VolChgHighA','m1MarginDownBull','d2LowDivBull','p1LowDivBackup','v1HighVol20',
 's1SentALow','r1VolRatioLow','r2bSpecialGlobal','n2NorthOutConcept','v2Vol20Gt25',
 's2SentHs300Low','w1BackupDecline','a1BullAllStop','v3Vol20LowPct','ad1AdlineHot','excludeTierNone']
ALLKEYS=FRONT+GATE+T1KEYS
A9KEYS=['excludeSpecialBear','n2NovSpecialIndustry','janMidRating','janMidSpecial','k2c5HkChase','r7MayReinforced','excludeAuxCross','greedy15','bullAuxBackupStop','t1LowTurnSpecial','q1QvixLowPct','m1MarginDownBull','v1HighVol20','r1VolRatioLow','k3ConceptBuy','r2bSpecialGlobal','r2gLowRatingQ3']
NEW15KEYS=['r10May6NonMay','greedy15','janMidSpecial','k2c5HkChase','k3ConceptBuy','declinePhaseSpecial','n1NorthOutflow','t1LowTurnSpecial','d1LowDivYield','q1QvixLowPct','h1VolChgHighA','m1MarginDownBull','p1LowDivBackup','r2bSpecialGlobal','excludeTierNone']
NEW14KEYS=[k for k in NEW15KEYS if k!='excludeTierNone']  # new14 = NEW15 去 excludeTierNone(与 common.js _KELLY_FADE_MODE_PRESETS new14 键集逐位一致)
def filtersForBase(base):
    f={k:False for k in ALLKEYS}
    keys=A9KEYS if base=='a9' else NEW14KEYS if base=='new14' else NEW15KEYS if base=='new15' else []
    for k in keys: f[k]=True
    return f

# ---- legacy specs(common.js _KELLY_FADE_LEGACY_SPECS) ----
import copy
LEGACY={
 'excludeAux':{'gate':0,'any':[{'sig':'buy_aux'}]},
 'marketTiming':{'gate':0,'any':[{'mstateNotTrue':1}]},
 'excludeMonth':{'gate':0,'any':[{'mmIn':('03','05')}]},
 'excludeRatingLow':{'gate':0,'any':[{'ratingIsLow':1}]},
 'excludeAuxCross':{'gate':0,'any':[{'sig':'buy_aux','mmIn':('03','05')}]},
 'excludeSpecialBear':{'gate':0,'any':[{'sig':'buy_special','tierIn':('熊市·主跌','下降期')}]},
 'legacyMa60Special':{'gate':0,'any':[{'sig':'buy_special','mstateFalse':1}]},
 'declinePhaseSpecial':{'gate':0,'any':[{'sig':'buy_special','tierAll':'下降期'}]},
 'excludeSpecialBearCyb':{'gate':0,'any':[{'sig':'buy_special','tierCybIn':('熊市·主跌','下降期')}]},
 'bullAuxBackupStop':{'gate':0,'any':[{'sigIn':('buy_aux','buy_backup'),'tier':'牛市·主升'}]},
 'n1MarTueHigh':{'gate':1,'any':[{'mm':'03','wd':2,'bpb':'high'}]},
 'n2NovSpecialIndustry':{'gate':1,'any':[{'sig':'buy_special','mm':'11','mkt':'industry'}]},
 'r8PureNonMay':{'gate':1,'any':[{'mm':'03','wd':2,'bpb':'high'},{'sig':'buy_special','mm':'11','mkt':'industry'},{'sig':'buy_special','mm':'11','wd':0}]},
 'n3NovSpecialMon':{'gate':1,'any':[{'sig':'buy_special','mm':'11','wd':0}]},
 'n4AMay':{'gate':1,'any':[{'mkt':'a','mm':'05'}]},
 'r7MayReinforced':{'gate':1,'any':[{'mkt':'a','mm':'05'},{'rat':'mid','mm':'05'},{'mm':'05','bpb':'vlow'},{'mm':'03','wd':2,'bpb':'high'},{'sig':'buy_special','mm':'11','mkt':'industry'},{'sig':'buy_special','mm':'11','wd':0}]},
 'n5MayVlow':{'gate':1,'any':[{'mm':'05','bpb':'vlow'}]},
 'n6MidMay':{'gate':1,'any':[{'rat':'mid','mm':'05'}]},
 'r10May6NonMay':{'gate':1,'any':[{'mm':'05'},{'mm':'03','wd':2,'bpb':'high'},{'sig':'buy_special','mm':'11','mkt':'industry'},{'sig':'buy_special','mm':'11','wd':0},{'sig':'buy_special','mm':'11','bpb':'low'},{'sig':'buy_special','mm':'03','mkt':'industry'},{'mm':'03','wd':2,'sig':'buy_aux'}]},
 'v4cSimple':{'gate':1,'any':[{'mm':'03','wd':2,'sig':'buy_aux'}]},
 'v4b':{'gate':1,'any':[{'mkt':'a','mm':'05','sig':'buy_special','etf':'related'}]},
 'greedy7':{'gate':1,'any':[{'sig':'buy_special','mm':'05'},{'sig':'buy_special','mm':'11','mkt':'concept'},{'sig':'buy_special','mm':'03'},{'sig':'buy_aux','mm':'01'},{'q':2,'bpb':'vlow','sig':'buy_aux','mkt':'concept'},{'sig':'buy','mm':'01'},{'mm':'03','wd':2,'mkt':'concept','rat':'low'}]},
 'v4d':{'gate':1,'any':[{'mm':'12','wd':1,'sig':'buy_aux','tsMax':50}]},
 'v4j':{'gate':1,'any':[{'mm':'05','bpb':'vlow','sig':'buy_special'}]},
 'v4i':{'gate':1,'any':[{'sig':'buy_special','mm':'05','mkt':'concept','wd':0}]},
 'greedy10':{'gate':1,'any':[{'sig':'buy_special','mm':'05'},{'sig':'buy_special','mm':'11','mkt':'concept'},{'sig':'buy_special','mm':'03'},{'sig':'buy_aux','mm':'01'},{'q':2,'bpb':'vlow','sig':'buy_aux','mkt':'concept'},{'sig':'buy','mm':'01'},{'mm':'03','wd':2,'mkt':'concept','rat':'low'},{'sig':'buy_aux','mm':'12','tsMax':50},{'mm':'06','bpb':'vlow','rat':'low'},{'sig':'buy_aux','mm':'05'}]},
 'v4f':{'gate':1,'any':[{'sig':'buy','mm':'06','wd':2,'etf':'related'}]},
 'v4g':{'gate':1,'any':[{'mkt':'global','q':1,'sig':'buy_aux','rat':'low'}]},
 'v4m':{'gate':1,'any':[{'sig':'buy_special','mm':'09','wd':2}]},
 'v4k':{'gate':1,'any':[{'sig':'buy','mm':'01','bpb':'high'}]},
 'greedy15':{'gate':1,'any':[{'sig':'buy_special','mm':'05'},{'sig':'buy_special','mm':'11','mkt':'concept'},{'sig':'buy_special','mm':'03'},{'sig':'buy_aux','mm':'01'},{'q':2,'bpb':'vlow','sig':'buy_aux','mkt':'concept'},{'sig':'buy','mm':'01'},{'mm':'03','wd':2,'mkt':'concept','rat':'low'},{'sig':'buy_aux','mm':'12','tsMax':50},{'mm':'06','bpb':'vlow','rat':'low'},{'sig':'buy_aux','mm':'05'},{'sig':'buy_special','mm':'11','mkt':'industry'},{'mm':'04','wd':1,'mkt':'concept','tsMax':50},{'mkt':'global','q':1,'sig':'buy_aux','rat':'low'},{'mm':'01','bpb':'low','sig':'buy_special','mkt':'concept'},{'sig':'buy_special','mm':'09','wd':2}]},
 'a5NovMidSpecial':{'gate':1,'any':[{'sig':'buy_special','mm':'11','ddMin':11,'ddMax':20}]},
 'a45NovMidLateSpecial':{'gate':1,'any':[{'sig':'buy_special','mm':'11','ddMin':11}]},
 'janMidRating':{'gate':1,'any':[{'mm':'01','ddMin':11,'ddMax':20,'rat':'mid'}]},
 'janMidSpecial':{'gate':1,'any':[{'sig':'buy_special','mm':'01','ddMin':11,'ddMax':20}]},
 'k2c5HkChase':{'gate':1,'any':[{'sigIn':('buy_special','buy_backup'),'mkt':'hk'}]},
 'k3ConceptBuy':{'gate':1,'any':[{'sig':'buy','mkt':'concept'}]},
}
def specHit(key, c):
    sp=LEGACY.get(key)
    if not sp: return False
    for p in sp['any']:
        ok=True
        for cond_key,val in p.items():
            if cond_key=='sig' and c['sig']!=val: ok=False; break
            if cond_key=='sigIn' and c['sig'] not in val: ok=False; break
            if cond_key=='mm' and c['mm']!=val: ok=False; break
            if cond_key=='mmIn' and c['mm'] not in val: ok=False; break
            if cond_key=='ddMin' and not (c['dd']>=val): ok=False; break
            if cond_key=='ddMax' and not (c['dd']<=val): ok=False; break
            if cond_key=='wd' and c['wd']!=val: ok=False; break
            if cond_key=='bpb' and c['bpb']!=val: ok=False; break
            if cond_key=='q' and c['q']!=val: ok=False; break
            if cond_key=='tsMax' and not (float(c['ts'])<val): ok=False; break
            if cond_key=='mkt' and c['mktD']!=val: ok=False; break
            if cond_key=='etf' and c['etfD']!=val: ok=False; break
            if cond_key=='rat' and c['ratD']!=val: ok=False; break
            if cond_key=='tier' and c.get('tier','')!=val: ok=False; break
            if cond_key=='tierIn' and c.get('tier','') not in val: ok=False; break
            if cond_key=='tierAll' and c.get('tierAll','')!=val: ok=False; break
            if cond_key=='tierCybIn' and c.get('tierCyb','') not in val: ok=False; break
            if cond_key=='ratingIsLow' and c['rating']!='low': ok=False; break
            if cond_key=='mstateNotTrue' and c['mstate'] is True: ok=False; break
            if cond_key=='mstateFalse' and c['mstate'] is not False: ok=False; break
        if ok: return True
    return False

# ---- month mask(lab.js _kellyMonthMask) ----
MMASK={
 'a5NovMidSpecial':1<<10,'a45NovMidLateSpecial':1<<10,'n1MarTueHigh':1<<2,'n2NovSpecialIndustry':1<<10,
 'r8PureNonMay':(1<<2)|(1<<10),'n3NovSpecialMon':1<<10,'n4AMay':1<<4,'r7MayReinforced':(1<<4)|(1<<2)|(1<<10),
 'n5MayVlow':1<<4,'n6MidMay':1<<4,'r10May6NonMay':(1<<4)|(1<<2)|(1<<10),
 'v4cSimple':1<<2,'v4b':1<<4,'greedy7':(1<<4)|(1<<10)|(1<<2)|(1<<0)|(1<<3)|(1<<5),
 'v4d':1<<11,'v4j':1<<4,'v4i':1<<4,'greedy10':(1<<4)|(1<<10)|(1<<2)|(1<<0)|(1<<3)|(1<<5)|(1<<11),
 'v4f':1<<5,'v4g':(1<<0)|(1<<1)|(1<<2),'v4m':1<<8,'v4k':1<<0,
 'greedy15':(1<<0)|(1<<1)|(1<<2)|(1<<3)|(1<<4)|(1<<5)|(1<<8)|(1<<10)|(1<<11),
 'janMidRating':1<<0,'janMidSpecial':1<<0,'k2c5HkChase':0x1FFF
}

# ---- _kellyBuildTradeDims(全象限 key->mkt/rating) ----
tradedims={}
for qk,md in quads.items():
    parts=qk.split('_'); dimType=parts[0]; dimVal='_'.join(parts[1:])
    for mk,arr in md.items():
        for t in arr:
            key='|'.join([str(t[fIdx['signal_date']] or ''),str(t[fIdx['index_id']] or ''),str(t[fIdx['signal']] or ''),str(t[fIdx['buy_date']] or ''),str(t[fIdx['etf_code']] or ''),str(t[fIdx['sell_date']] or '')])
            td=tradedims.setdefault(key,{})
            td[dimType]=dimVal

def buyWeekday(s):
    if not s or len(s)<8: return -1
    import datetime
    y,m,d=int(s[:4]),int(s[4:6]),int(s[6:8])
    # 对齐 lab.js _kellyBuyWeekday: 返回 0=Mon..6=Sun
    return datetime.date(y,m,d).weekday()

def buypriceBin(p):
    if p is None: return ""
    if p<=0.841441: return "vlow"
    if p<=1.015314: return "low"
    if p<=1.194593: return "mid"
    if p<=1.446645: return "high"
    return "vhigh"

def tradeFeatures(t):
    bd=str(t[fIdx['buy_date']] or ''); mm=bd[4:6]; dd=int(bd[6:8] or 0)
    sig=str(t[fIdx['signal']] or '')
    wd=buyWeekday(bd); bpb=buypriceBin(t[fIdx['buy_price']])
    dk='|'.join([str(t[fIdx['signal_date']] or ''),str(t[fIdx['index_id']] or ''),sig,bd,str(t[fIdx['etf_code']] or ''),str(t[fIdx['sell_date']] or '')])
    dims=tradedims.get(dk,{})
    ts=float(t[fIdx['track_score']]) if t[fIdx['track_score']] is not None else 999
    etfD=str(t[fIdx['track_tier']] or '')
    q=math.ceil(int(mm)/3) if mm else 0
    return {'mm':mm,'dd':dd,'sig':sig,'wd':wd,'bpb':bpb,'mktD':dims.get('mkt',''),'ratD':dims.get('rating',''),'ts':ts,'etfD':etfD,'q':q}

# ---- T1 spec(kelly_loss_features meta.rules)+features ----
specmap={r['key']:r for r in FEAT.get('meta',{}).get('rules',[])}
feat_series={k:v for k,v in FEAT.get('features',{}).items()}
def lossRuleHit(key, ctx):
    spec=specmap.get(key)
    if not spec: return False
    if spec.get('feature'):
        series=feat_series.get(spec['feature'])
        v=series.get(str(ctx['date'] or '')) if series else None
        if v is None: return False
        if spec.get('direction')=='low':
            if not (v<spec['threshold']): return False
        else:
            if not (v>spec['threshold']): return False
    if spec.get('sig') is not None and str(ctx['sig'] or '')!=spec['sig']: return False
    if spec.get('tier') is not None and str(ctx['tier'] or '')!=spec['tier']: return False
    if spec.get('mkt') is not None and str(ctx['mkt'] or '')!=spec['mkt']: return False
    if spec.get('track_tier') is not None:
        tt=str(ctx['track_tier'] or '')
        if isinstance(spec['track_tier'],list):
            if tt not in spec['track_tier']: return False
        else:
            if tt!=spec['track_tier']: return False
    if spec.get('rating') is not None:
        if str(ctx['rating'] or '')!=spec['rating']: return False
        tv=999 if (ctx['ts'] is None or ctx['ts']=='') else float(ctx['ts'])
        if not (tv<spec['max_ts']): return False
        if str(ctx['smonth'] or '') not in spec['months']: return False
    return True

def activeMonthMask(f):
    mask=0
    for k,v in MMASK.items():
        if f.get(k): mask|=v
    return mask

# ---- _kellyPassesFadeFilters(t, filters) ----
def passesFade(t, filters, monthMask):
    fc=None
    for k in FRONT:
        if not filters[k]: continue
        if fc is None:
            fc={'sig':str(t[fIdx['signal']] or ''),'mm':str(t[fIdx['buy_date']] or '')[4:6],
                'rating':str(t[fIdx['rating']] or ''),'tier':str(t[fIdx['market_tier']] or ''),
                'tierAll':str(t[fIdx['market_tier_all']] or ''),'tierCyb':str(t[fIdx['market_tier_cyb']] or ''),
                'mstate':t[fIdx['market_state']]}
        if specHit(k,fc): return False
    v3on=any(filters[k] for k in ['n1MarTueHigh','n2NovSpecialIndustry','r8PureNonMay','n3NovSpecialMon','n4AMay','r7MayReinforced','n5MayVlow','n6MidMay','r10May6NonMay'])
    v4on=any(filters[k] for k in ['greedy7','greedy10','greedy15','v4cSimple','v4b','v4d','v4j','v4i','v4f','v4g','v4m','v4k'])
    r3on=any(filters[k] for k in ['a5NovMidSpecial','a45NovMidLateSpecial'])
    janOn=any(filters[k] for k in ['janMidRating','janMidSpecial'])
    k2on=any(filters[k] for k in ['k2c5HkChase','k3ConceptBuy'])
    if v3on or v4on or r3on or janOn or k2on:
        mmStr=str(t[fIdx['buy_date']] or '')[4:6]
        mmInt=int(mmStr) if mmStr else 0
        if mmInt and not (monthMask & (1<<(mmInt-1))): return True
        feats=tradeFeatures(t)
        for k in GATE:
            if filters[k] and specHit(k,feats): return False
    m20on=any(filters[k] for k in T1KEYS)
    if m20on:
        bd20=str(t[fIdx['buy_date']] or '')
        sd20=str(t[fIdx['signal_date']] or '')
        sig20=str(t[fIdx['signal']] or '')
        dk20='|'.join([sd20,str(t[fIdx['index_id']] or ''),sig20,bd20,str(t[fIdx['etf_code']] or ''),str(t[fIdx['sell_date']] or '')])
        mkt20=(tradedims.get(dk20,{}) or {}).get('mkt','')
        tt_v=t[fIdx['track_tier']]
        tt='null' if tt_v is None else ('' if tt_v is None else str(tt_v))
        ctx20={'sig':sig20,'mkt':mkt20,'tier':str(t[fIdx['market_tier']] or ''),
               'track_tier':tt,'date':bd20,'smonth':sd20[4:6],
               'rating':str(t[fIdx['rating']] or ''),'ts':t[fIdx['track_score']]}
        for k in T1KEYS:
            if filters[k] and lossRuleHit(k,ctx20): return False
    return True

# ---- 费率重算(lab.js _kellyRecomputeTrade, KELLY_ORIG_SLIPPAGE=0.001) ----
def isShEtf(ec): return ec.startswith('51') or ec.startswith('58')
def recompute(t, feeParams, buyAmount):
    bp=t[fIdx['buy_price']] or 0
    sp=t[fIdx['sell_price']] or 0
    cp=t[fIdx['current_price']] or 0
    ec=str(t[fIdx['etf_code']] or '')
    sellDate=str(t[fIdx['sell_date']] or '')
    if bp<=0: return {'profit':0,'return_pct':0}
    closeBuy=bp/(1+0.001)
    closeSell=(sp/(1-0.001)) if sellDate else cp
    c=feeParams['commission_rate']; s=feeParams['slippage']; minC=feeParams['min_commission']
    sh=feeParams['transfer_fee_rate_sh'] if isShEtf(ec) else 0
    stamp=feeParams['stamp_duty_rate']
    buyPriceNew=closeBuy*(1+s)
    if buyPriceNew<=0: return {'profit':0,'return_pct':0}
    sharesNew=buyAmount/(buyPriceNew*(1+c+sh))
    grossNew=sharesNew*buyPriceNew
    commBuy=grossNew*c
    if commBuy<minC:
        sharesNew=(buyAmount-minC)/(buyPriceNew*(1+sh))
        grossNew=sharesNew*buyPriceNew
        commBuy=minC
    sellPriceNew=closeSell*(1-s)
    sellAmountNew=sharesNew*sellPriceNew
    commSell=max(sellAmountNew*c,minC)
    transferFeeSell=sellAmountNew*sh
    stampDuty=sellAmountNew*stamp
    netNew=sellAmountNew-commSell-transferFeeSell-stampDuty
    profitNew=netNew-buyAmount
    return {'profit':round(profitNew*10000)/10000,'return_pct':round(profitNew/buyAmount*100*10000)/10000}

ETFDEF={'commission_rate':0.00005,'min_commission':0.1,'slippage':0.001,'transfer_fee_rate_sh':0.00001,'stamp_duty_rate':0}

def baseKey(t):
    return '|'.join([str(t[fIdx['signal_date']] or ''),str(t[fIdx['index_id']] or ''),str(t[fIdx['signal']] or ''),str(t[fIdx['buy_date']] or ''),str(t[fIdx['etf_code']] or '')])

def positionCapKeptKeys(pool,K):
    kept={}
    if not K or K<=0 or not pool: return kept
    RRANK={'high':0,'mid':1,'low':2,'':3}
    SRANK={'buy_backup':0,'buy':1,'buy_aux':2,'buy_special':3,'':9}
    byDate={}
    for x in pool:
        sd=str(x[fIdx['signal_date']] or '')
        if not sd: continue
        byDate.setdefault(sd,[]).append(x)
    for sd,rows in byDate.items():
        # 与 JS Array.sort 同源: track_score DESC -> rating(high>mid>low) -> signal(buy_backup>buy>buy_aux>buy_special) -> buy_date ASC
        # Python sorted 稳定(同 key 保持注入顺序=pool 收集序=rating_high/mid/low 顺序), 与 JS 稳定 sort 语义等价
        rows.sort(key=lambda x: (
            -(float(x[fIdx['track_score']]) if x[fIdx['track_score']] is not None else -1000),
            RRANK.get(str(x[fIdx['rating']] or ''),3),
            SRANK.get(str(x[fIdx['signal']] or ''),9),
            str(x[fIdx['buy_date']] or '')))
        # 注意: track_score is None 时 JS 用 -1, 但 None 数据极少且 rating_high 无; 用 -1000 尾部等价
        n=min(K,len(rows))
        for j in range(n): kept[baseKey(rows[j])]=True
    return kept

def collectBasePool(passFn):
    pool=[]; seen={}
    rks=['rating_high','rating_mid','rating_low']
    for rk in rks:
        for mk in sellModes:
            arr=quads.get(rk,{}).get(mk,[]) or []
            for t in arr:
                if passFn and not passFn(t): continue
                bk=baseKey(t)
                if bk not in seen:
                    seen[bk]=1; pool.append(t)
    return pool

def dayCounts(kept):
    m={}
    for k in kept:
        sd=str(k).split('|')[0]
        if sd: m[sd]=m.get(sd,0)+1
    return m

def perTradeAmount(sd,dc):
    if dc and dc>0: return BUY_AMT/dc
    return BUY_AMT

def passesFadeNoBull(t, filters, monthMask):
    f2=dict(filters); f2['bullAuxBackupStop']=False
    return passesFade(t,f2,monthMask)

MODES=['A','B','C','D','E','F','J','G','H','I']
def isLong(mk): return mk in ('G','H','I')
PERIODS=['y1','y3','y5','y10','all']
PERIOD_LABEL={'y1':'近1年','y3':'近3年','y5':'近5年','y10':'近10年','all':'全部'}

# ── 本次调研公共常量/数据 ────────────────────────────────────────────────────
F=fIdx
SD=F['signal_date']; BD=F['buy_date']; SEL=F['sell_date']; ET=F['etf_code']
TS=F['track_score']; RT=F['rating']
NAV=json.load(open(os.path.join(DATA_DIR,'accum_nav_map.json')))
FEE=dict(commission_rate=0.00005,min_commission=0.1,slippage=0.001,transfer_fee_rate_sh=0.00001,stamp_duty_rate=0)
SENT='99999999'
try:
    _s06doc=json.load(open(os.path.join(DATA_DIR,'kelly_mode_s06_state.json')))
    _default_end=str(_s06doc.get('coverage_end') or '20261225').replace('-','')
except Exception:
    _default_end='20261225'
EVAL_END=os.environ.get('SAME_ETF_EVAL_END',_default_end)

def _load_calendar():
    cands=[]
    if CAL_PATH: cands.append(CAL_PATH)
    cands.append(os.path.join(DATA_DIR,'index','hs300-all.json'))
    cands.append(os.path.join(REPO,'data','trade_dates.txt'))
    for p in cands:
        if not p or not os.path.exists(p): continue
        try:
            if p.endswith('.json'):
                d=json.load(open(p)); ds=sorted(str(x[0]) for x in d.get('ohlc',[]) if x and len(x)>=1)
            else:
                ds=[x for x in open(p).read().split() if len(x)==8 and x.isdigit()]
            ds=[x for x in ds if x]
            if ds: return sorted(set(ds))
        except Exception:
            continue
    # 兜底: 用交易表的 signal_date/sell_date 并集
    ds=set()
    for qk,md in (quads or {}).items():
        for mk,arr in (md or {}).items():
            for t in arr:
                if t[SD]: ds.add(str(t[SD]))
                if t[SEL]: ds.add(str(t[SEL]))
    return sorted(ds)

CAL=_load_calendar(); CI={d:i for i,d in enumerate(CAL)}
BEARS=[('2015股灾','20150615','20160229'),('2018单边熊','20180101','20181231'),('2022阴跌','20220101','20221031'),('2024初微盘崩','20240101','20240229'),('2026近端','20260101',EVAL_END)]

def getF6(d):
    b=s06base(d); return filtersForBase(b) if b else None
def pfFull(t):
    f6=getF6(str(t[SD] or ''))
    if not f6: return True
    return passesFade(t,f6,activeMonthMask(f6))
def pfNB(t):
    f6=getF6(str(t[SD] or ''))
    if not f6: return True
    return passesFadeNoBull(t,f6,activeMonthMask(f6))

def select(mk, pf):
    pool=collectBasePool(pf); kept=positionCapKeptKeys(pool,1)
    dc={}
    for k in kept:
        sd=k.split('|')[0]; dc[sd]=dc.get(sd,0)+1
    rows=[]; seen=set()
    for rk in ['rating_high','rating_mid','rating_low']:
        for t in (quads.get(rk,{}).get(mk,[]) or []):
            k=baseKey(t)
            if k in seen or k not in kept: continue
            if not pf(t): continue
            seen.add(k); rows.append(t)
    rows.sort(key=lambda t:(str(t[SD]), str(t[ET])))
    out=[]
    for t in rows:
        sd=str(t[SD]); amt=perTradeAmount(sd,dc.get(sd))
        r=recompute(t,ETFDEF,amt)
        out.append(dict(t=t, key=baseKey(t), sd=sd, bd=str(t[BD]), xd=str(t[SEL] or ''),
            etf=str(t[ET] or ''), ts=(float(t[TS]) if t[TS] is not None else None),
            rating=str(t[RT] or ''), sig=str(t[F['signal']] or ''), idx=str(t[F['index_id']] or ''),
            amount=amt, buy_price=float(t[F['buy_price']] or 0), sell_price=float(t[F['sell_price']] or 0),
            current_price=float(t[F['current_price']] or 0), base_profit=r['profit'], base_rp=r['return_pct'],
            hold_days=t[F['hold_days']] or 0, market_state=t[F['market_state']]))
    return out, dc

def recompute_amt(t, amt):
    return recompute(t, ETFDEF, amt)

def recompute_exit(rec, exit_date, exit_price):
    """按新出场日/价重算一笔(金额=rec.amount)"""
    # t 是列式数组,复制后按字段重算
    t=list(rec['t'])
    t[F['sell_date']]=exit_date
    t[F['sell_price']]=exit_price
    if not exit_date:
        t[F['current_price']]=exit_price
    return recompute(t, ETFDEF, rec['amount'])

def tdays(a,b):
    ia=CI.get(a); ib=CI.get(b)
    return (ib-ia) if (ia is not None and ib is not None) else None

def dayspan(bd,sd):
    if not bd or not sd or sd<bd: return 0
    d1=datetime.date(int(bd[:4]),int(bd[4:6]),int(bd[6:8])); d2=datetime.date(int(sd[:4]),int(sd[4:6]),int(sd[6:8]))
    return max(round((d2-d1).days),0)

def is_sh(code): return code.startswith('51') or code.startswith('58')

def realize_real(lot, dt):
    m=NAV.get(lot['etf']); nav=m.get(dt) if m else None
    if not nav or nav<=0: return None
    bp=lot['buy_price']
    if bp<=0: return dict(profit=0,return_pct=0,hold_days=dayspan(lot['bd'],dt),sell_price=0)
    c=FEE['commission_rate']; s=FEE['slippage']; minC=FEE['min_commission']; sh=FEE['transfer_fee_rate_sh'] if is_sh(lot['etf']) else 0; stamp=0
    buyPriceNew=bp
    amt=lot['amount']
    sharesNew=amt/(buyPriceNew*(1+c+sh)); grossNew=sharesNew*buyPriceNew; commBuy=grossNew*c
    if commBuy<minC:
        sharesNew=(amt-minC)/(buyPriceNew*(1+sh)); grossNew=sharesNew*buyPriceNew; commBuy=minC
    sellPriceNew=nav*(1-s); sellAmountNew=sharesNew*sellPriceNew
    commSell=max(sellAmountNew*c,minC); net=sellAmountNew-commSell-sellAmountNew*sh-sellAmountNew*stamp
    pr=round((net-amt)*10000)/10000
    return dict(profit=pr,return_pct=round((net-amt)/amt*100*10000)/10000,hold_days=dayspan(lot['bd'],dt),sell_price=sellPriceNew)

# ---------- 统一事件驱动仿真 ----------
def simulate(base_rows, mode, variant, cap=None, cap_etf=None, strength='track_score', amount_fn=None, cap_etf_mode='skip'):
    """base_rows: 选中的信号(未处理重叠), 每行 dict(见 select)
    variant: 'A基线'|'B防重叠'|'C合并加仓'|'D单标的上限'|'E择优加仓'|'F仅权重(由amount_fn处理)'
    cap: G 的 P3d 强制平仓上限(元); A 模式 None
    cap_etf: D 的单标的累计金额上限
    """
    rows=[dict(r) for r in base_rows]
    if amount_fn:
        for r in rows: r['amount']=amount_fn(r)
    buys=collections.defaultdict(list)
    for r in rows:
        r['xd0']=r['xd']  # 原始计划出场
        buys[r['sd']].append(r)
    # 收集事件日期(原始出场日 + 合并可能产生更早出场,动态加入)
    dates=set(buys.keys())
    for r in rows:
        if r['xd']: dates.add(r['xd'])
    open_lots=[]; done=[]; cur=0.0; peak=0.0; forced=[]

    def close_lot(lot, dt, profit, rp, hd, sp):
        done.append(dict(profit=profit, return_pct=rp, bd=lot['bd'], xd=dt, hold_days=hd, amount=lot['amount'],
                         etf=lot['etf'], buy_price=lot['buy_price'], sell_price=sp, ts=lot['ts'], sig=lot['sig'],
                         rating=lot['rating'], forced=lot.get('forced',False), idx=lot['idx']))
        return lot['amount']

    all_dates=sorted(set(dates) | set([r['xd'] for r in rows if r['xd']]))
    # 迭代到不再出现新日期(C 合并会把新出场日引入;出场日必然<=原始出场,已包含)
    for dt in all_dates:
        # 1) 自然出场
        keep=[]
        for lot in open_lots:
            if lot['xd']==dt and not lot.get('closed'):
                cur-=close_lot(lot, dt, lot['profit'], lot['rp'], lot['hold_days'], lot['sell_price'])
                lot['closed']=True
            else: keep.append(lot)
        open_lots=keep
        # 2) 当日新买
        day=buys.get(dt) or []
        for r in day:
            same=[l for l in open_lots if l['etf']==r['etf'] and not l.get('closed')]
            exit_date=r['xd']; exit_price=r['sell_price']; hold=r['hold_days']; current=r['current_price']
            skip=False; merged=False
            if same:
                if variant=='B防重叠':
                    skip=True
                elif variant=='C合并加仓':
                    # 跟随最早有限出场(无有限出场=继续持有)
                    exits=[l['xd'] for l in same if l.get('xd')]
                    if exits:
                        ed=min(exits)
                        # 取同 etf 同出场日的那笔的价格
                        cand=[l for l in same if l.get('xd')==ed]
                        ep=cand[0]['sell_price'] if cand else exit_price
                        exit_date=ed; exit_price=ep; hold=(tdays(r['bd'],ed) if tdays(r['bd'],ed) is not None else dayspan(r['bd'],ed)); current=0.0
                    else:
                        exit_date=''; exit_price=0.0; current=same[0].get('current_price') or current; hold=0
                    merged=True
                elif variant=='D单标的上限':
                    held=sum(l['amount'] for l in same)
                    if cap_etf_mode=='trim':
                        if held>=cap_etf-1e-6: skip=True
                        else: r['amount']=min(r['amount'], cap_etf-held)
                    else:
                        if held+r['amount']>cap_etf+1e-6: skip=True
                elif variant=='E择优加仓':
                    if strength=='track_score':
                        sv=r['ts'] if r['ts'] is not None else -1
                        ov=max((l['ts'] if l['ts'] is not None else -1) for l in same)
                    else:
                        RR={'high':3,'mid':2,'low':1,'':0}
                        sv=RR.get(r['rating'],0)*1000+(r['ts'] or 0)
                        ov=max(RR.get(l['rating'],0)*1000+(l['ts'] or 0) for l in same)
                    if not (sv>ov): skip=True
            if skip: continue
            # 2b) D postcap: 先预演 cap 强平, 用「强平后」同ETF持仓判断上限
            if cap and variant=='D单标的上限' and cap_etf_mode=='postcap':
                day_total=r['amount']; needed=cur+day_total-cap
                tmp=[l for l in open_lots if not l.get('closed')]; sold=[]
                while needed>1e-6 and tmp:
                    sel=None; selbuy=None
                    for ot in tmp:
                        if dayspan(ot['bd'],dt)<=3:
                            if sel is None or ot['bd']<selbuy: sel=ot; selbuy=ot['bd']
                    if sel is None: sel=min(tmp,key=lambda x:x['bd'])
                    sold.append(sel); tmp.remove(sel); needed-=sel['amount']
                held_after=sum(l['amount'] for l in tmp if l['etf']==r['etf'])
                if held_after+r['amount']>cap_etf+1e-6: skip=True
                # 若允许, 后续正常 cap 强平会得到同一 sold 集合
            if skip: continue
            # 3) cap 强平(仅G;强平对象=当前 open lots)
            if cap:
                day_total=r['amount']
                needed=cur+day_total-cap
                while needed>1e-6 and open_lots:
                    sel=None; selbuy=None
                    for ot in open_lots:
                        if ot.get('closed'): continue
                        if dayspan(ot['bd'],dt)<=3:
                            if sel is None or ot['bd']<selbuy: sel=ot; selbuy=ot['bd']
                    if sel is None:
                        sel=min(open_lots,key=lambda x:x['bd'])
                    sel['forced']=True
                    rr=realize_real(sel,dt)
                    if rr is None:
                        # nav 缺失: 跳过该强平(记 forced_missing), 继续尝试其它
                        sel['closed']='missing'; open_lots.remove(sel); forced.append(dict(reason='nav_missing',etf=sel['etf'],dt=dt)); continue
                    cur-=close_lot(sel, dt, rr['profit'], rr['return_pct'], rr['hold_days'], rr['sell_price'])
                    forced.append(dict(reason='p3d',etf=sel['etf'],dt=dt,profit=rr['profit']))
                    sel['closed']='p3d'; open_lots.remove(sel)
                    needed=cur+day_total-cap
                if needed>1e-6:
                    # 仍超 cap(无仓可强平): 跳过当日买入
                    continue
            lot=dict(etf=r['etf'], bd=r['bd'], xd=exit_date, sell_date=exit_date, amount=r['amount'],
                     buy_price=r['buy_price'], sell_price=exit_price, current_price=current,
                     profit=None, rp=None, hold_days=hold, ts=r['ts'], sig=r['sig'], rating=r['rating'], idx=r['idx'], merged=merged)
            # 未出场: 用原 profit 预计算(持仓中)
            if exit_date:
                rr=recompute_exit(r, exit_date, exit_price)
            else:
                rr=recompute(_hold_row(r['t'], current), ETFDEF, r['amount']) if current else dict(profit=r['base_profit'], return_pct=r['base_rp'])
            lot['profit']=rr['profit']; lot['rp']=rr['return_pct']; lot['hold_days']=rr.get('hold_days',hold)
            open_lots.append(lot); cur+=r['amount']
        peak=max(peak,cur)
    for lot in open_lots:
        if lot.get('closed'): continue
        done.append(dict(profit=lot['profit'], return_pct=lot['rp'], bd=lot['bd'], xd='', hold_days=lot['hold_days'],
                         amount=lot['amount'], etf=lot['etf'], buy_price=lot['buy_price'], sell_price=lot['sell_price'],
                         ts=lot['ts'], sig=lot['sig'], rating=lot['rating'], forced=False, idx=lot['idx']))
    return done, peak, forced

def _hold_row(t, current):
    r=list(t); r[F['sell_date']]=''; r[F['sell_price']]=0; r[F['current_price']]=current; return r

def metrics(rows, base=10000):
    rows=[r for r in rows if r.get('profit') is not None]
    n=len(rows)
    if n==0: return dict(n=0)
    net=round(sum(r['profit'] for r in rows),4)
    wins=sum(1 for r in rows if r['profit']>0)
    # peak capital scan(同前端先减后加)
    ev={}
    for r in rows:
        bd=r['bd']; sd=r['xd'] or SENT
        ev.setdefault(bd,[0,0])[0]+=r['amount']; ev.setdefault(sd,[0,0])[1]+=r['amount']
    cur=peak=0
    for d in sorted(ev):
        cur-=ev[d][1]; cur+=ev[d][0]; peak=max(peak,cur)
    st=sorted(rows,key=lambda r:(r['xd'] or EVAL_END)); cum=pk=mdd=0; peakday=None; valley=None
    for r in st:
        cum+=r['profit']
        if cum>pk: pk=cum; peakday=r['xd']
        if pk-cum>mdd: mdd=pk-cum; valley=(r['xd'] or EVAL_END)
    # recovery
    rec=None
    if valley:
        cum2=0; pk2=0
        for r in st:
            cum2+=r['profit']; pk2=max(pk2,cum2)
            if r['xd'] and r['xd']>valley and cum2>=pk2 and (pk2-cum2)==0:
                # 简化: 首次回到峰值(需知道峰值金额)
                pass
    # per-ETF max exposure
    edeltas=collections.defaultdict(lambda:collections.defaultdict(lambda:[0,0]))
    for r in rows:
        edeltas[r['etf']][r['bd']][0]+=r['amount']; edeltas[r['etf']][r['xd'] or SENT][1]+=r['amount']
    etf_max={}; etf_max_day={}
    for etf,dd in edeltas.items():
        c=0; mx=0; mxd=None
        for d in sorted(dd):
            c+=dd[d][0]-dd[d][1]
            if c>mx: mx=c; mxd=d
        etf_max[etf]=mx; etf_max_day[etf]=mxd
    top=sorted(etf_max.items(),key=lambda kv:-kv[1])[:1]
    # 同ETF重叠(按实际执行行)
    by=collections.defaultdict(list)
    for r in rows: by[r['etf']].append(r)
    ov=0
    for etf,rs in by.items():
        rs.sort(key=lambda r:r['bd'])
        for i,r in enumerate(rs):
            if any((p['xd']=='' or p['xd']>r['bd']) for p in rs[:i]): ov+=1
    max_same=max((etf_max[e]//base for e in etf_max), default=0)
    return dict(n=n, net=net, invested=round(sum(r['amount'] for r in rows),2), peak=round(peak,2),
                ret=round(net/peak*100,4) if peak else 0, mdd=round(mdd,2), mddpct=round(mdd/(n*base)*100,4), mdd_peak_pct=round(mdd/peak*100,2) if peak else 0,
                win=round(wins/n*100,2), avg_hold=round(sum(r['hold_days'] for r in rows)/n,2),
                max_etf=top[0][0] if top else None, max_etf_amt=top[0][1] if top else 0,
                max_etf_day=etf_max_day.get(top[0][0]) if top else None,
                max_etf_share=round(top[0][1]/peak*100,1) if top and peak else 0,
                overlap=ov, overlap_pct=round(ov/n*100,1))

def maxdd_detail(rows):
    rows=[r for r in rows if r.get('profit') is not None]
    st=sorted(rows,key=lambda r:r['xd'] or SENT)
    cum=0; pk=0; mdd=0; peak_date=None; valley=None
    curve=[]
    for r in st:
        cum+=r['profit']; curve.append((r['xd'] or SENT,cum))
        if cum>pk: pk=cum; peak_date=r['xd']
        if pk-cum>mdd: mdd=pk-cum; valley=(r['xd'] or EVAL_END)
    # recovery: first date after valley where cum >= the peak value at valley time
    recover=None; recover_days=None
    if valley:
        # recompute running peak at valley
        cum=0; pk=0; peak_at_valley=None
        for r in st:
            cum+=r['profit']
            if cum>pk: pk=cum
            if r['xd']==valley:
                peak_at_valley=pk; break
        cum=0
        seen=False
        for r in st:
            cum+=r['profit']
            if r['xd']==valley: seen=True
            if seen and r['xd'] and r['xd']>valley and cum>=peak_at_valley:
                recover=r['xd']; break
        if recover and valley in CI and recover in CI: recover_days=CI[recover]-CI[valley]
    return dict(mdd=round(mdd,2),dd_peak=peak_date,dd_valley=valley,recover=recover,recover_td=recover_days)

def yearly(rows):
    by=collections.defaultdict(list)
    for r in rows:
        if r.get('profit') is None: continue
        by[r['bd'][:4]].append(r)
    out={}
    for y,rs in sorted(by.items()):
        net=sum(r['profit'] for r in rs); n=len(rs)
        ev={}
        for r in rs:
            ev.setdefault(r['bd'],[0,0])[0]+=r['amount']; ev.setdefault(r['xd'] or SENT,[0,0])[1]+=r['amount']
        cur=peak=0
        for d in sorted(ev):
            cur-=ev[d][1]; cur+=ev[d][0]; peak=max(peak,cur)
        out[y]=dict(n=n,net=round(net,2),peak=peak,ret=round(net/peak*100,2) if peak else 0)
    return out

def halfsplit(rows):
    by=yearly(rows)
    ys=sorted(by)
    half=len(ys)//2
    def agg(sub):
        net=sum(by[y]['net'] for y in sub)
        # 分半峰值用合并交易算,不按年峰值加总(防虚高)
        rs=[r for r in rows if r.get('profit') is not None and r['bd'][:4] in sub]
        ev={}
        for r in rs:
            ev.setdefault(r['bd'],[0,0])[0]+=r['amount']; ev.setdefault(r['xd'] or SENT,[0,0])[1]+=r['amount']
        cur=peak=0
        for d in sorted(ev):
            cur-=ev[d][1]; cur+=ev[d][0]; peak=max(peak,cur)
        return dict(years=f'{sub[0]}-{sub[-1]}',n=len(rs),net=round(net,2),peak=peak,ret=round(net/peak*100,2) if peak else 0)
    return [agg(ys[:half]),agg(ys[half:])]

BEARS=[('2015股灾','20150615','20160229'),('2018单边熊','20180101','20181231'),('2022阴跌','20220101','20221031'),('2024初微盘崩','20240101','20240229'),('2026近端','20260101','20261225')]
def bear(rows):
    out={}
    for name,s,e in BEARS:
        rs=[r for r in rows if r.get('profit') is not None and s<=r['bd']<=e]
        net=sum(r['profit'] for r in rs)
        ev={}
        for r in rs:
            ev.setdefault(r['bd'],[0,0])[0]+=r['amount']; ev.setdefault(r['xd'] or SENT,[0,0])[1]+=r['amount']
        cur=peak=0
        for d in sorted(ev):
            cur-=ev[d][1]; cur+=ev[d][0]; peak=max(peak,cur)
        out[name]=dict(n=len(rs),net=round(net,2),peak=peak,ret=round(net/peak*100,2) if peak else 0)
    return out

# ============================================================================
#  以下为本次调研新增: 选样(含 K>1 同日 ETF 去重) / 频率统计 / 组合仿真(已在上面) / 主程序
# ============================================================================
def select_k(mk, pf, K=1, etf_dedupe=True):
    """按 signal_date 排序取 top-K; K>1 默认按 etf_code 同日去重(与 nextday_plan_generator 一致)。
    返回 (rows, dedupe_events)。"""
    pool=collectBasePool(pf)
    bydate=collections.defaultdict(list)
    for t in pool: bydate[str(t[SD] or '')].append(t)
    kept=set(); day_n={}; dedupe_events=[]
    RR={'high':0,'mid':1,'low':2,'':3}; SR={'buy_backup':0,'buy':1,'buy_aux':2,'buy_special':3,'':9}
    for sd,rows in bydate.items():
        rows=sorted(rows,key=lambda x:(-(float(x[TS]) if x[TS] is not None else -1), RR.get(str(x[RT] or ''),3), SR.get(str(x[F['signal']] or ''),9), str(x[BD] or '')))
        picked=[]; seen=set()
        for r in rows:
            code=str(r[ET] or '')
            if etf_dedupe and code in seen:
                dedupe_events.append((sd,code)); continue
            seen.add(code); picked.append(r)
            if len(picked)>=K: break
        for r in picked: kept.add(baseKey(r))
        day_n[sd]=len(picked)
    out=[]; seen=set()
    for rk in ['rating_high','rating_mid','rating_low']:
        for t in (quads.get(rk,{}).get(mk,[]) or []):
            k=baseKey(t)
            if k in seen or k not in kept: continue
            if not pf(t): continue
            seen.add(k)
            sd=str(t[SD]); amt=10000.0/day_n.get(sd,1)
            r=recompute(t,ETFDEF,amt)
            out.append(dict(t=t,key=k,sd=sd,bd=str(t[BD]),xd=str(t[SEL] or ''),etf=str(t[ET] or ''),
                ts=(float(t[TS]) if t[TS] is not None else None),rating=str(t[RT] or ''),
                sig=str(t[F['signal']] or ''),idx=str(t[F['index_id']] or ''),amount=amt,
                buy_price=float(t[F['buy_price']] or 0),sell_price=float(t[F['sell_price']] or 0),
                current_price=float(t[F['current_price']] or 0),base_profit=r['profit'],base_rp=r['return_pct'],
                hold_days=t[F['hold_days']] or 0,market_state=t[F['market_state']]))
    out.sort(key=lambda r:(r['sd'],r['etf']))
    return out, dedupe_events

# ---------- 波动率(从 ETF 前复权 OHLC 现算, 防前视: 只用信号日及之前) ----------
_OHLC_CACHE={}; _VOL_CACHE={}
def _etf_ohlc(code):
    if code in _OHLC_CACHE: return _OHLC_CACHE[code]
    p=os.path.join(DATA_DIR,'etf',code+'-all.json')
    rows=[]
    if os.path.exists(p):
        try:
            d=json.load(open(p))
            rows=[(str(x[0]),float(x[4])) for x in d.get('ohlc',[]) if x and len(x)>=5]
            rows.sort()
        except Exception:
            rows=[]
    _OHLC_CACHE[code]=rows
    return rows

def vol_of(r):
    key=(r['etf'],r['sd'])
    if key in _VOL_CACHE: return _VOL_CACHE[key]
    rows=_etf_ohlc(r['etf']); idx=None
    for i,(d,c) in enumerate(rows):
        if d==r['sd']: idx=i; break
    if idx is None:
        prev=[i for i,(d,c) in enumerate(rows) if d<=r['sd']]
        idx=prev[-1] if prev else None
    if idx is None or idx<20:
        _VOL_CACHE[key]={'ok':False}; return _VOL_CACHE[key]
    closes=[c for d,c in rows[idx-20:idx+1]]
    if any((c is None or c<=0) for c in closes):
        _VOL_CACHE[key]={'ok':False}; return _VOL_CACHE[key]
    rets=[math.log(closes[i]/closes[i-1]) for i in range(1,len(closes))]
    mean=sum(rets)/len(rets); var=sum((x-mean)**2 for x in rets)/(len(rets)-1)
    vol=math.sqrt(var)*math.sqrt(252)*100
    seg=rows[max(0,idx-13):idx+1]; trs=[]
    for j in range(1,len(seg)):
        h=float(json.loads('0')) if False else None
    # ATR14% 用 hi/lo 需原始 5 列, 这里简化只用 close 波动; 需要 ATR 时从另一函数读
    _VOL_CACHE[key]={'ok':True,'vol20':round(vol,4),'atr14pct':None}
    return _VOL_CACHE[key]

def vol_of_atr(code,date):
    # 单独从 ohlc 读 hi/lo 算 ATR14%
    p=os.path.join(DATA_DIR,'etf',code+'-all.json')
    if not os.path.exists(p): return None
    try:
        d=json.load(open(p)); rows=[x for x in d.get('ohlc',[]) if x and len(x)>=5]; rows.sort(key=lambda x:str(x[0]))
    except Exception: return None
    idx=None
    for i,x in enumerate(rows):
        if str(x[0])==date: idx=i; break
    if idx is None:
        prev=[i for i,x in enumerate(rows) if str(x[0])<=date]; idx=prev[-1] if prev else None
    if idx is None or idx<14: return None
    seg=rows[max(0,idx-13):idx+1]; trs=[]
    for j in range(1,len(seg)):
        h=float(seg[j][2]); l=float(seg[j][3]); pc=float(seg[j-1][4])
        trs.append(max(h-l,abs(h-pc),abs(l-pc)))
    return round((sum(trs)/len(trs))/float(rows[idx][4])*100,4) if trs else None

def amount_fn_factory(rows,kind='vol',scale=1.0):
    vals=[]
    for r in rows:
        if kind=='vol':
            v=vol_of(r); vals.append(v['vol20'] if v.get('ok') else None)
        else:
            vals.append(vol_of_atr(r['etf'],r['sd']))
    valid=[x for x in vals if x]
    if not valid: return lambda r:10000.0
    med=statistics.median(valid)
    raw=[(med/x if x else 1.0) for x in vals]
    lo,hi=0.5,2.0
    w=[max(lo,min(hi,x)) for x in raw]
    for _ in range(50):
        sc=len(w)/sum(w); w=[max(lo,min(hi,x*sc)) for x in w]
        if abs(sum(w)-len(w))<1e-9: break
    if scale!=1.0: w=[x*scale for x in w]
    m={r['key']:10000.0*ww for r,ww in zip(rows,w)}
    return lambda r:m.get(r['key'],10000.0)

# ---------- 频率统计 ----------
def _as_rec(r):
    if isinstance(r,dict): return r
    return dict(etf=str(r[ET] or ''),sd=str(r[SD] or ''),bd=str(r[BD] or ''),xd=str(r[SEL] or ''),
        amount=10000.0,ts=(float(r[TS]) if r[TS] is not None else None),rating=str(r[RT] or ''),
        sig=str(r[F['signal']] or ''),idx=str(r[F['index_id']] or ''))

def etfday_dedup(rows):
    d={}
    for t in rows:
        r=_as_rec(t); key=(r['etf'],r['sd'])
        if key not in d: d[key]=r
    return list(d.values())

def gap_stats(rows,label):
    ed=etfday_dedup(rows)
    by=collections.defaultdict(list)
    for t in ed: by[t['etf']].append(t['sd'])
    gaps=[]; pairs=[]
    for etf,ds in by.items():
        ds=sorted(set(ds))
        for a,b in zip(ds,ds[1:]):
            g=tdays(a,b)
            if g is None: continue
            gaps.append(g); pairs.append((etf,a,b,g))
    n=len(gaps)
    dist=collections.Counter()
    for g in gaps: dist[g if g<=10 else '>10']+=1
    # 信号级: 上一交易日同ETF也有信号
    dayset=set((t['etf'],t['sd']) for t in ed)
    rep=0
    for t in ed:
        i=CI.get(t['sd'])
        if i and i-1>=0 and (t['etf'],CAL[i-1]) in dayset: rep+=1
    r=dict(label=label,n_trades=len(rows),n_etfdays=len(ed),n_etfs=len(by),
        dmin=min(t['sd'] for t in ed),dmax=max(t['sd'] for t in ed),
        pairs=n,gap1=sum(1 for g in gaps if g==1),gap2=sum(1 for g in gaps if g==2),
        gap_le5=sum(1 for g in gaps if 1<=g<=5),gap_le10=sum(1 for g in gaps if 1<=g<=10),
        signal_repeat=rep,dist=dict((str(k),v) for k,v in sorted(dist.items(),key=lambda kv:(isinstance(kv[0],str),str(kv[0]).zfill(3)))),
        median=statistics.median(gaps) if gaps else None,
        q25=sorted(gaps)[int(len(gaps)*.25)] if gaps else None,
        q75=sorted(gaps)[int(len(gaps)*.75)] if gaps else None,
        q90=sorted(gaps)[int(len(gaps)*.90)] if gaps else None)
    return r

def overlap_stats(rows,label):
    recs=[dict(etf=r['etf'],bd=r['bd'],xd=r['xd'],amount=r['amount']) for r in (_as_rec(x) for x in rows)]
    by=collections.defaultdict(list)
    for r in recs: by[r['etf']].append(r)
    ov=[]; prior=collections.Counter()
    for etf,rs in by.items():
        rs.sort(key=lambda x:x['bd'])
        for i,r in enumerate(rs):
            still=[p for p in rs[:i] if (not p['xd']) or p['xd']>r['bd']]
            if still:
                ov.append((etf,r['bd'],len(still)))
                prior[sum(p['amount'] for p in still)]+=1
    # 每日单ETF最大暴露
    day=collections.defaultdict(float); edeltas=collections.defaultdict(lambda:collections.defaultdict(lambda:[0,0]))
    for r in recs:
        edeltas[r['etf']][r['bd']][0]+=r['amount']; edeltas[r['etf']][r['xd'] or SENT][1]+=r['amount']
    for etf,dd in edeltas.items():
        c=0
        for d in sorted(dd):
            c+=dd[d][0]-dd[d][1]; day[d]=max(day[d],c)
    days=[d for d in day if '20110101'<=d<=EVAL_END]; nd=len(days)
    return dict(label=label,n=len(rows),overlap=len(ov),overlap_pct=round(len(ov)/len(rows)*100,1) if rows else 0,
        prior_amount_dist={str(k):v for k,v in sorted(prior.items())},
        conc_days={str(th):sum(1 for d in days if day[d]>=th) for th in [20000,30000,50000,60000]},
        conc_days_n=nd,
        max_single_etf=max(day.values()) if day else 0,
        max_single_etf_day=max(day,key=lambda d:day[d]) if day else None)

def yearly_freq(rows):
    by=collections.defaultdict(list); etf_days=collections.defaultdict(set)
    for t in rows:
        r=_as_rec(t); y=r['sd'][:4]; by[y].append(r); etf_days[y].add(r['etf'])
    # gap1 per year
    ed=etfday_dedup(rows); pairs=collections.defaultdict(list)
    by_etf=collections.defaultdict(list)
    for t in ed: by_etf[t['etf']].append(t['sd'])
    for etf,ds in by_etf.items():
        ds=sorted(set(ds))
        for a,b in zip(ds,ds[1:]):
            if CI.get(b,0)-CI.get(a,0)==1: pairs[b[:4]].append((etf,b))
    return {y:dict(n=len(rs),etfs=len(etf_days[y]),gap1=len(pairs.get(y,[]))) for y,rs in sorted(by.items())}

def print_gap(r):
    print(f"[{r['label']}] 基笔={r['n_trades']} ETF日={r['n_etfdays']} distinctETF={r['n_etfs']} 范围={r['dmin']}~{r['dmax']}")
    print(f"  同ETF相邻对={r['pairs']}  gap=1:{r['gap1']}({r['gap1']/r['pairs']*100:.1f}%)  gap=2:{r['gap2']}({r['gap2']/r['pairs']*100:.1f}%)  1..5:{r['gap_le5']}({r['gap_le5']/r['pairs']*100:.1f}%)  1..10:{r['gap_le10']}({r['gap_le10']/r['pairs']*100:.1f}%)")
    print(f"  信号级 上一交易日同ETF={r['signal_repeat']}/{r['n_etfdays']}({r['signal_repeat']/r['n_etfdays']*100:.1f}%)  间隔 median={r['median']} q25={r['q25']} q75={r['q75']} q90={r['q90']}")
    print(f"  gap分布={r['dist']}")

def print_metrics_table(title,res):
    print('\n### '+title)
    print('%-16s %5s %12s %9s %8s %9s %7s %6s %10s %7s %7s %8s'%('variant','n','net','peak','ret%','mdd','mdd/pk','win%','maxETF','share%','ovl%','forced'))
    for k,m in res.items():
        print('%-16s %5d %12.1f %9.0f %8.2f %9.1f %6.2f%% %6.2f %10.0f %6.1f%% %6.1f%% %8d'%(
            k,m['n'],m['net'],m['peak'],m['ret'],m['mdd'],m.get('mdd_peak_pct',0),m['win'],
            m['max_etf_amt'],m['max_etf_share'],m['overlap_pct'],m.get('forced',0)))

def pack(m):
    """精简 JSON 输出(保留报告所需维度)"""
    return dict(n=m.get('n'),net=m.get('net'),peak=m.get('peak'),ret=m.get('ret'),mdd=m.get('mdd'),
        mdd_peak_pct=m.get('mdd_peak_pct'),win=m.get('win'),avg_hold=m.get('avg_hold'),
        max_etf_amt=m.get('max_etf_amt'),max_etf_share=m.get('max_etf_share'),overlap_pct=m.get('overlap_pct'),
        forced=m.get('forced'),dd=m.get('dd'),half=m.get('half'),bear=m.get('bear'),yearly=m.get('yearly'))

def main():
    ap=argparse.ArgumentParser(description='同标的重叠信号调研(频率+方案对比)')
    ap.add_argument('--data-dir', default=DATA_DIR)
    ap.add_argument('--calendar', default=CAL_PATH)
    ap.add_argument('--json-out', default='')
    ap.add_argument('--phase', default='all', choices=['1','2','all'])
    ap.add_argument('--assert-baseline', action='store_true', help='断言 20261227 快照基线 A/G 净利(逐位对账)')
    args=ap.parse_args()
    set_s06(os.path.join(DATA_DIR,'kelly_mode_s06_state.json'))
    A,_=select_k('A',pfFull,1); G,_=select_k('G',pfNB,1)
    out={}
    if args.phase in ('1','all'):
        raw=[]; seen=set()
        for rk in ['rating_high','rating_mid','rating_low']:
            for t in (quads.get(rk,{}).get('A',[]) or []):
                k=baseKey(t)
                if k not in seen: seen.add(k); raw.append(t)
        pops=[('RAW 全部买信号',raw),('S06过滤基笔',collectBasePool(pfFull)),('K=1选中 A',A),('K=1选中 G',G)]
        out['phase1']=[]
        for lab,rows in pops:
            g=gap_stats(rows,lab); o=overlap_stats(rows,lab)
            g['overlap']=o; out['phase1'].append(g)
            print_gap(g)
            print(f"  未平仓又出信号={o['overlap']}/{o['n']}({o['overlap_pct']}%) 已持有金额分布={o['prior_amount_dist']}")
            print(f"  同日单ETF>=2万:{o['conc_days']['20000']}/{o['conc_days_n']}天 >=3万:{o['conc_days']['30000']} >=5万:{o['conc_days']['50000']} 最大单ETF={o['max_single_etf']}元({o['max_single_etf_day']})")
        print('\n按年(K=1 A):',yearly_freq(A))
        # 同日去重核对
        _,de2a=select_k('A',pfFull,2); _,de2g=select_k('G',pfNB,2)
        poolA=collectBasePool(pfFull); by=collections.defaultdict(set)
        for t in poolA: by[(str(t[SD]),str(t[ET]))].add(baseKey(t))
        dupgroups=sum(1 for v in by.values() if len(v)>1)
        print(f"\n同日去重核对: K=1 每日仅 1 档(结构上无同日重复); K>1 计划生成器按 etf_code 去重"
              f"(nextday_plan_generator.py:873-890); K=2 去重事件 A={len(de2a)} G={len(de2g)};"
              f" 池内同日同ETF多基笔组={dupgroups}(K=1 只会留 1 个)")
        out['same_day_dedupe']=dict(k2_dedupe_A=len(de2a),k2_dedupe_G=len(de2g),pool_dup_groups=dupgroups)
    if args.phase in ('2','all'):
        base={}; base_rows={}
        for mk,pf,cap in [('A',pfFull,None),('G',pfNB,100000)]:
            rows=select_k(mk,pf,1)[0]
            # 基线
            rb,_,_=simulate(rows,mk,'A基线',cap=cap)
            m=metrics(rb); m['forced']=0
            m['dd']=maxdd_detail(rb); m['yearly']=yearly(rb); m['half']=halfsplit(rb); m['bear']=bear(rb)
            base[mk]=m; base_rows[mk]=rb
            print_metrics_table(f'{mk} 基线 K=1',{'A基线':m})
            print('  half:',[(h['years'],h['net'],h['ret']) for h in m['half']])
            print('  bear:',{k:v['net'] for k,v in m['bear'].items()})
        if args.assert_baseline:
            assert abs(base['A']['net']-150110.7972)<0.01, base['A']['net']
            assert abs(base['G']['net']-128590.6214)<0.01, base['G']['net']
            print('\n[基线断言 PASS] A=+150,110.7972 / G=+128,590.6214(2026-12-27 云上快照)')
        out['phase2']={}
        out['phase2']['executed_overlap']={mk:overlap_stats(base_rows[mk],mk+' baseline executed') for mk in base_rows}
        print('\n[执行后口径] A/G 基线重叠/集中度:',{mk:{k:v for k,v in o.items() if k in ('n','overlap','overlap_pct','prior_amount_dist','conc_days','conc_days_n','max_single_etf','max_single_etf_day')} for mk,o in out['phase2']['executed_overlap'].items()})
        # 方案矩阵
        variants=[('A基线',dict(variant='A基线')),('B防重叠',dict(variant='B防重叠')),
            ('C合并加仓',dict(variant='C合并加仓')),('D上限2万',dict(variant='D单标的上限',cap_etf=20000)),
            ('D上限3万',dict(variant='D单标的上限',cap_etf=30000)),('D上限5万',dict(variant='D单标的上限',cap_etf=50000)),('E择优(ts)',dict(variant='E择优加仓',strength='track_score')),
            ('E择优(rating)',dict(variant='E择优加仓',strength='rating')),('F波动率',dict(variant='A基线',afn='vol')),
            ('F_ATR',dict(variant='A基线',afn='atr')),('F波动率+D2万',dict(variant='D单标的上限',cap_etf=20000,afn='vol'))]
        for mk,pf,cap in [('A',pfFull,None),('G',pfNB,100000)]:
            rows=select_k(mk,pf,1)[0]; res={}
            for name,kw0 in variants:
                kw=dict(kw0); afn=kw.pop('afn',None)
                a=amount_fn_factory(rows,afn) if afn else None
                rr,_,forced=simulate(rows,mk,kw.get('variant','A基线'),cap=cap,cap_etf=kw.get('cap_etf'),
                    strength=kw.get('strength','track_score'),amount_fn=a)
                m=metrics(rr); m['forced']=len(forced)
                m['dd']=maxdd_detail(rr); m['yearly']=yearly(rr); m['half']=halfsplit(rr); m['bear']=bear(rr)
                res[name]=m
            # F 同资金缩放
            pkF=res['F波动率']['peak']; sc=100000.0/pkF
            rr,_,forced=simulate(rows,mk,'A基线',cap=cap,amount_fn=amount_fn_factory(rows,'vol',scale=sc))
            m=metrics(rr); m['forced']=len(forced); m['dd']=maxdd_detail(rr); m['yearly']=yearly(rr)
            m['half']=halfsplit(rr); m['bear']=bear(rr); res['F波动率_同资金']=m
            print_metrics_table(f'{mk} 方案矩阵 K=1',res)
            out['phase2'][mk+'_K1']={k:pack(v) for k,v in res.items()}
        # G cap 敏感性
        caps=[50000,100000,150000,200000]; out['phase2']['G_cap']={}
        print('\n### G cap 敏感性(净利)')
        for cap in caps:
            row={}
            for name,variant,cap_etf in [('基线','A基线',None),('B','B防重叠',None),('D2','D单标的上限',20000),('F+D2','D单标的上限',20000)]:
                a=amount_fn_factory(G,'vol') if name=='F+D2' else None
                rr,_,fr=simulate(G,'G',variant,cap=cap,cap_etf=cap_etf,amount_fn=a)
                m=metrics(rr); row[name]=dict(net=m['net'],mdd=m['mdd'],mdd_peak_pct=m.get('mdd_peak_pct'),ret=m['ret'],max_etf=m['max_etf_amt'],forced=len(fr))
            print(f'  cap{cap//10000}万:',{k:v['net'] for k,v in row.items()})
            out['phase2']['G_cap'][f'cap{cap//10000}万']=row
        # K=2/3
        for K in (2,3):
            for mk,pf,cap in [('A',pfFull,None),('G',pfNB,100000)]:
                rows=select_k(mk,pf,K)[0]; res={}
                for name,variant,cap_etf in [('A基线','A基线',None),('B防重叠','B防重叠',None),('D上限2万','D单标的上限',20000),('D上限3万','D单标的上限',30000)]:
                    rr,_,fr=simulate(rows,mk,variant,cap=cap,cap_etf=cap_etf)
                    m=metrics(rr); m['forced']=len(fr); res[name]=m
                print_metrics_table(f'{mk} K={K}',res)
                out['phase2'][f'{mk}_K{K}']={k:pack(v) for k,v in res.items()}
        # 按年/熊市/回撤 供报告引用
        out['phase2']['anchors']={'A_baseline_net':base['A']['net'],'G_baseline_net':base['G']['net'],
            'A_baseline_mdd':base['A']['mdd'],'G_baseline_mdd':base['G']['mdd']}
    if args.json_out:
        json.dump(out,open(args.json_out,'w'),ensure_ascii=False,indent=1)
        print('\nWROTE',args.json_out)
    return out

if __name__=='__main__':
    main()
