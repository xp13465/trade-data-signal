
# -*- coding: utf-8 -*-
"""重建 2026-11-22 线上 trades 文件的 11-19 等效输入(只读, 供复现)。

规则(与 2026-11-22 原文件等效):
  - signal_date <= 20261119 保留; 之后的行丢弃;
  - sell_date <= 20261119: 已平仓, 原样保留;
  - sell_date > 20261119 或空: 视为持仓中, sell_date 置空, current_price = 20261119 accum_nav
    (价格来自云上权威库 etf_daily, 已按 16 个相关 ETF 逐个查询, 见 PX_1119)。
输出: skt_recon_1119.json
"""
import json, os
SRC='/tmp/hot-metrics-repro-20261130/skt_cloud.json'
DST='/tmp/hot-metrics-repro-20261130/skt_recon_1119.json'
PX_1119={'159213':0.9604,'159289':0.7885,'159372':1.1597,'159513':1.4758,'159549':1.2568,
 '159583':1.9154,'159697':1.2077,'159843':0.5706,'159866':1.4688,'160638':1.0994,
 '513080':1.5944,'513650':1.7356,'515210':1.2448,'560770':0.7959,'561470':1.0524,'562810':1.0807}
ASOF='20261119'
d=json.load(open(SRC)); f=d['fields']; idx={x:i for i,x in enumerate(f)}
out={k:v for k,v in d.items() if k!='quadrants'}
q2={}; n_hold=n_keep=0; miss=set()
for qk,modes in d['quadrants'].items():
    q2[qk]={}
    for mk,arr in (modes or {}).items():
        keep=[]
        for t in arr or []:
            sd=str(t[idx['signal_date']] or ''); xd=str(t[idx['sell_date']] or '')
            if sd>ASOF: continue
            if xd!='' and xd<=ASOF:
                keep.append(t); n_keep+=1
            else:
                t=list(t); code=str(t[idx['etf_code']] or '')
                if code in PX_1119:
                    t[idx['current_price']]=PX_1119[code]; t[idx['sell_date']]=''
                    keep.append(t); n_hold+=1
                else:
                    miss.add(code); keep.append(t); n_keep+=1
        q2[qk][mk]=keep
out['quadrants']=q2
json.dump(out,open(DST,'w'),ensure_ascii=False)
print('kept_closed',n_keep,'holdings',n_hold,'missing_codes',len(miss),'->',DST)
