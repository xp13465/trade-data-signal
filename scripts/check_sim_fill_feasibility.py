#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""check_sim_fill_feasibility.py — 模拟交易账本成交可行性机检(2026-12-05 仿真保真度根治, 任务 STEP 5)。

只读对账(不改任何账本行); 违规 → 非零退出 + 违规清单; 历史遗留(159103 类同源开盘价)
→ WARN 告警不阻断(历史 6 笔保留 price_kind=open 不重算, UI 标「开盘价」, 拍板见
docs/auto-trade/execution-semantics-contract.md)。

逐笔核对(exec_semantics 契约 + sim_fill_engine 判定, 同一逻辑不复制副本):
  R1 no_bar_snapshot    FAIL  引擎口径(execution_mode=quote/limit)成交却无 bar 快照事件
                             且未显式标 unverified_no_bar —— 可行性主张无数据依据。
  R2 price_outside_bar   FAIL  账本价不在成交依据 bar [low, high](159103 案 0.600 不在
                             [0.613, 0.617] 就是这一类; 引擎 check_price_against_bar 同判定)。
  R3 time_kind_mismatch  FAIL  声称成交时点与 price_kind 语义矛盾:
                             price_kind=intraday ⇒ bar_time 非空且 fill_time==bar_time;
                             price_kind=open    ⇒ fill_time ∈ {09:30, 22:45}(开盘价口径链)。
                             豁免/降级(2026-12-05 返修 F1, 防「挂上即红」狼来了):
                             ① feasibility_status=unverified_no_bar → 豁免(与 R1 同款:
                               引擎契约合法显式状态「无 bar 不冒充」, 无 bar 可核无从谈
                               fill_time==bar_time; 机检不得对本方合法产出报 FAIL);
                             ② legacy 行(execution_mode IS NULL, 旧代码历史产出) → 降 WARN
                               不阻断 —— 旧卖出代码形态(kind=intraday/fill_time=14:55/
                               无 bar_time)是历史真实行, 历史遗留本脚本方针=WARN 不重算。
  R4 bad_price_source    FAIL  execution_mode 非空但 price_source 不在契约 PRICE_SOURCES。
  R5 qty_price_amount    WARN  shares_real×price_raw 与 gross 明显失衡(>5%)或缺量。
  R6 same_source_recheck WARN  旧链路同源自证(成交价=开盘价口径, 复核源也是 etf_daily_open):
                             引擎 same_source_recheck 判 True ⇒ 不是独立复核, 只标
                             same_source, 不得当 confirmed 依据(159103 历史类, 保留不重算)。

用法:
  python3 scripts/check_sim_fill_feasibility.py [--db data/sim_trade.db] \
      [--since 20261101] [--json]
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import exec_semantics as sem  # noqa: E402
import sim_fill_engine as engine  # noqa: E402

# price_kind=open 的合法 fill_time(开盘价口径链: buy_fill 09:30 / settle 复核 22:45)
OPEN_FILL_TIMES = ("09:30", "22:45")
QTY_GROSS_TOL = 0.05   # R5 相对失衡阈值(5%)


def _load_bars_from_events(con: sqlite3.Connection, order_id: str) -> list:
    """该订单最近一条 bar_snapshot 事件的 bar(转 engine.Bar; 无=None)——与 settle 复核同源。

    与 sim_trade_trigger._latest_bar_snapshot 同一判定逻辑; 此处独立实现第二份读取
    (对账脚本不许 import 业务写路径, 只共享引擎/契约模块)。
    """
    row = con.execute(
        "SELECT payload FROM sim_trade_event WHERE event_type='bar_snapshot' AND order_id=? "
        "ORDER BY event_at DESC, created_at DESC LIMIT 1", (order_id,)).fetchone()
    if not row or not row[0]:
        return []
    try:
        bar = json.loads(row[0]).get("bar")
    except (ValueError, TypeError):
        return []
    if not isinstance(bar, dict) or not bar.get("time"):
        return []
    try:
        return [engine.Bar(time=engine._norm_time(bar["time"]), open=float(bar["open"]),
                           high=float(bar["high"]), low=float(bar["low"]),
                           close=float(bar["close"]), volume=float(bar.get("volume") or 0),
                           interval=str(bar.get("interval") or "5min"))]
    except (KeyError, TypeError, ValueError):
        return []


def check_fill(con: sqlite3.Connection, f: sqlite3.Row) -> list[dict]:
    """逐笔核对一条 fill, 返回违规/告警项列表。"""
    issues: list[dict] = []
    mode = f["execution_mode"]
    kind = f["price_kind"] or ""
    fill_time = f["fill_time"] or ""
    source = f["price_source"] or ""

    def add(code: str, level: str, **detail):
        issues.append({"rule": code, "level": level, "order_id": f["order_id"],
                       "fill_id": f["fill_id"], "side": f["side"],
                       "fill_date": f["fill_date"], "etf_code": f["etf_code"],
                       **detail})

    # R4 价格源可追溯(execution_mode 非空 = 新口径行)
    if mode and source and source not in sem.PRICE_SOURCES:
        add("bad_price_source", "FAIL", price_source=source,
            legal=list(sem.PRICE_SOURCES))

    # R1/R2 引擎口径: bar 快照核对
    if mode in (sem.MODE_QUOTE_AT_ACTION, sem.MODE_LIMIT_OPEN_FALLBACK_1455):
        bars = _load_bars_from_events(con, f["order_id"])
        if not bars:
            if (f["feasibility_status"] != sem.FEASIBILITY_UNVERIFIED_NO_BAR
                    and f["status"] in ("confirmed", "provisional")):
                add("no_bar_snapshot", "FAIL",
                    feasibility_status=f["feasibility_status"],
                    detail="引擎口径成交但无 bar 快照且未显式标 unverified_no_bar")
        else:
            verdict = engine.check_price_against_bar(float(f["price_raw"]), bars, bars[0].time)
            if verdict["verdict"] == "unfillable":
                add("price_outside_bar", "FAIL", price_raw=f["price_raw"],
                    low=verdict.get("low"), high=verdict.get("high"),
                    bar_time=bars[0].time)

    # R3 时点-口径一致性(新口径行 FAIL; 2026-12-05 返修 F1 两类不再 FAIL):
    #   ① feasibility_status=unverified_no_bar → 豁免(与 R1 同款: 引擎契约合法显式
    #      「无 bar 不冒充」状态, 无 bar 可核, fill_time==bar_time 无从谈起);
    #   ② legacy 行(execution_mode IS NULL, 旧代码历史产出) → 降 WARN 不阻断
    #      (旧卖出形态 kind=intraday/fill_time=14:55/无 bar_time 是历史真实行,
    #       挂上即红=狼来了; 本脚本历史遗留方针=WARN 保留不重算)。
    #      判别力不受损: 越界价仍由 R2 抓(mode ∈ {quote,limit} 的行, 实测)。
    r3 = None
    if kind == "intraday":
        if not f["bar_time"] or fill_time != (f["bar_time"] or ""):
            r3 = dict(price_kind=kind, fill_time=fill_time,
                      bar_time=f["bar_time"],
                      detail="intraday 成交必须 bar_time 非空且 fill_time==bar_time(时点现价口径)")
    elif kind == "open":
        if fill_time not in OPEN_FILL_TIMES:
            r3 = dict(price_kind=kind, fill_time=fill_time,
                      legal=list(OPEN_FILL_TIMES),
                      detail="open 口径成交 fill_time 必须 09:30(买入)/22:45(复核)")
    elif kind and kind != "close":
        # close(收盘结算卖出)外不允许未知 price_kind
        r3 = dict(price_kind=kind, detail="未知 price_kind")
    if r3 is not None:
        if f["feasibility_status"] == sem.FEASIBILITY_UNVERIFIED_NO_BAR:
            pass   # 豁免①: 无 bar 显式不冒充(R1 同款), 契约合法状态
        elif mode is None:
            warn = dict(r3)
            warn["detail"] = r3["detail"] + "(legacy 历史行, 保留不重算)"
            add("time_kind_mismatch", "WARN", legacy=True, **warn)
        else:
            add("time_kind_mismatch", "FAIL", **r3)

    # R5 数量×价格 vs 金额 自洽(宽松, gross 可缺)
    shares = f["shares_real"] or 0
    gross = f["gross"]
    if shares <= 0 or not f["price_raw"] or f["price_raw"] <= 0:
        add("qty_price_amount", "WARN", shares_real=shares, price_raw=f["price_raw"],
            detail="份额或价格非正(部分成交留缺是既成事实, 告警级)")
    elif gross:
        expect = shares * float(f["price_raw"])
        if expect > 0 and abs(expect - float(gross)) / expect > QTY_GROSS_TOL:
            add("qty_price_amount", "WARN", shares_real=shares, price_raw=f["price_raw"],
                gross=float(gross), detail="shares×price 与 gross 失衡>5%")

    # R6 同源自证(历史遗留标注, 159103 类): 只告警不阻断
    if engine.same_source_recheck(kind, source or None, "etf_daily_open"):
        add("same_source_recheck", "WARN", price_kind=kind, price_source=source,
            detail="旧链路同源自证(开盘价成交+开盘价复核), 非独立复核; "
                   "历史行保留不重算(UI 标「开盘价」), 第 7 笔起新口径")
    return issues


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="模拟账本成交可行性机检(只读对账)")
    ap.add_argument("--db", default="data/sim_trade.db")
    ap.add_argument("--since", default=None, help="只核 fill_date >= 该日(YYYYMMDD)")
    ap.add_argument("--json", action="store_true", help="输出 JSON(默认人读文本)")
    args = ap.parse_args(argv)

    path = Path(args.db)
    if not path.exists():
        print(json.dumps({"error": f"db 不存在: {path}"}, ensure_ascii=False))
        return 2
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    try:
        sql = ("SELECT f.*, o.etf_code FROM sim_trade_fill f "
               "LEFT JOIN sim_trade_order o ON o.order_id=f.order_id")
        params: tuple = ()
        if args.since:
            sql += " WHERE f.fill_date >= ?"
            params = (args.since,)
        rows = con.execute(sql + " ORDER BY f.fill_date, f.fill_id", params).fetchall()
        issues: list[dict] = []
        for f in rows:
            issues.extend(check_fill(con, f))
        fails = [i for i in issues if i["level"] == "FAIL"]
        warns = [i for i in issues if i["level"] == "WARN"]
        report = {
            "db": str(path), "since": args.since, "checked": len(rows),
            "fail": len(fails), "warn": len(warns),
            "issues": issues,
        }
        if args.json:
            print(json.dumps(report, ensure_ascii=False, indent=2))
        else:
            print(f"核对 {len(rows)} 笔成交: FAIL={len(fails)} WARN={len(warns)}")
            for i in fails:
                print(f"[FAIL] {i['rule']} {i['fill_date']} {i.get('etf_code')} "
                      f"{i['side']} fill={i['fill_id'][:12]}… {i.get('detail', '')} "
                      f"price={i.get('price_raw')} low={i.get('low')} high={i.get('high')}")
            for i in warns:
                print(f"[WARN] {i['rule']} {i['fill_date']} {i.get('etf_code')} "
                      f"{i['side']} fill={i['fill_id'][:12]}… {i.get('detail', '')}")
        return 1 if fails else 0
    finally:
        con.close()


if __name__ == "__main__":
    sys.exit(main())
